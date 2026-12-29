"""Capture tab with a stub worker (Qt offscreen)."""
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtWidgets import QGroupBox  # noqa: E402

from metrideck.desk import colours  # noqa: E402
from metrideck.desk.config import DeskConfig  # noqa: E402
from metrideck.desk.status import StatusView  # noqa: E402
from metrideck.desk.window import MainWindow  # noqa: E402

from .conftest import make_capture  # noqa: E402
from .test_window import AMBER, GREEN, StubWorker  # noqa: E402


class Rig:
    def __init__(self, qtbot, tmp_path):
        self.worker = StubWorker()
        self.applied, self.captures = [], []
        self.worker.apply_settings = lambda d: self.applied.append(d)
        self.worker.request_capture = lambda n: self.captures.append(n)
        self.win = MainWindow(DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps"),
                              self.worker)
        qtbot.addWidget(self.win)
        self.tab = self.win.capture_tab
        self.worker.status_changed.emit(GREEN)
        self.worker.settings_read.emit({})          # the first read: the setup panel is usable from here


@pytest.fixture
def rig(qtbot, tmp_path):
    return Rig(qtbot, tmp_path)


def test_capture_tab_installed(rig):
    """The Waveforms tab is the oscilloscope list and the Hantek's page inside it."""
    assert rig.win.tabs.widget(0) is rig.win.instruments_page
    assert rig.win.tabs.tabText(0) == "Waveforms"
    assert rig.win.instruments_page.panels["hantek"] is rig.tab
    assert rig.win.instruments_page.current() == "hantek"


def test_capture_saved_before_shown(rig, qtbot):
    order = []
    lib, view = rig.tab.library, rig.tab.view
    orig_save, orig_show = lib.save_capture, view.show_capture
    lib.save_capture = lambda *a, **k: (order.append("save"), orig_save(*a, **k))[1]
    view.show_capture = lambda cap: (order.append("show"), orig_show(cap))[1]
    rig.tab.capture_saved.connect(lambda rec: order.append("signal"))
    rig.tab.name_edit.setText("my cap")
    with qtbot.waitSignal(rig.tab.capture_saved):
        rig.worker.captured.emit(make_capture(), {":TIMebase:SCALe": "1e-3"}, False)
    assert order == ["save", "show", "signal"]
    rec = rig.win.current_record
    assert rec.npz.exists() and rec.name == "my cap" and rec.client == "MetriDeck"
    assert rec.settings == {":TIMebase:SCALe": "1e-3"}


def test_frozen_capture_is_labeled_on_capture_and_reopened_analysis(rig, qtbot):
    from metrideck import Scope

    with Scope.open(fake=True) as scope:
        scope.capture()
        scope.running = False
        cap = scope.capture()
    panel = {":CHANnel1:SCALe": "0.01", ":CHANnel1:COUPling": "AC",
             ":TRIGger:EDGe:SOURce": "CHANnel1", ":TRIGger:EDGe:LEVel": "0.3"}
    with qtbot.waitSignal(rig.tab.capture_saved):
        rig.worker.captured.emit(cap, panel, False)

    reopened = rig.win.library.open_external(rig.win.current_record.npz)
    rig.win._on_open_external(reopened)
    analyse_view = rig.win.analyse_tab.view
    qtbot.waitUntil(lambda: "Frozen frame" in analyse_view.title())
    for view in (rig.tab.view, analyse_view):
        assert "Frozen frame" in view.title()
        assert not view.level_marker.isVisible()
        assert "10 V/div" in view.plot.getAxis("left").labelText
        assert "AC" not in view.plot.getAxis("left").labelText


def test_save_failure_still_shows(rig, qtbot):
    def boom(*a, **k):
        raise OSError("disk full")
    rig.tab.library.save_capture = boom
    rig.worker.captured.emit(make_capture(), {}, False)
    qtbot.waitUntil(lambda: bool(rig.tab.view.curves))
    assert "disk full" in rig.win.statusBar().currentMessage()


def test_live_frames_not_saved(rig, qtbot):
    rig.tab.live_button.click()
    assert "set_live" in rig.worker.calls
    rig.worker.captured.emit(make_capture(), {}, True)
    assert rig.tab.view.curves and rig.win.current_record is None
    assert rig.tab.library.list_captures() == []


def test_live_frame_in_flight_does_not_steal_the_name(rig, qtbot):
    rig.tab.live_button.click()
    rig.tab.name_edit.setText("mine")
    rig.tab.capture_button.click()
    rig.worker.captured.emit(make_capture(), {}, True)          # a Live frame lands first
    with qtbot.waitSignal(rig.tab.capture_saved):
        rig.worker.captured.emit(make_capture(), {}, False)
        rig.worker.capture_finished.emit(True, "")
    recs = rig.tab.library.list_captures()
    assert len(recs) == 1 and recs[0].name == "mine"


def test_save_does_not_block_gui(rig, qtbot):
    import time
    lib = rig.tab.library
    orig = lib.save_capture

    def slow(*a, **k):
        time.sleep(0.5)
        return orig(*a, **k)
    lib.save_capture = slow
    order, ticks = [], []
    view = rig.tab.view
    orig_show = view.show_capture
    view.show_capture = lambda cap: (order.append("show"), orig_show(cap))[1]
    rig.tab.capture_saved.connect(lambda r: order.append("signal"))
    rig.win.show()
    rig.worker.captured.emit(make_capture(), {}, False)
    assert rig.tab.progress.isVisibleTo(rig.tab) and rig.tab.progress.format() == "Saving…"
    from PySide6.QtCore import QTimer
    timer = QTimer()
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start(20)
    qtbot.waitUntil(lambda: "signal" in order, timeout=5000)
    timer.stop()
    assert len(ticks) >= 5 and order == ["show", "signal"]
    assert rig.tab.library.list_captures()
    assert not rig.tab.progress.isVisible()


def test_points_estimate_text(rig):
    rig.tab.points_combo.setCurrentIndex(2)          # 400k
    assert "s transfer" in rig.tab.estimate_label.text()
    rig.tab.points_combo.setCurrentIndex(4)          # 8M, one channel on
    assert rig.tab.estimate_label.text().startswith("≈ ")


def test_8m_two_channels_blocked(rig):
    rig.tab.ch_boxes[1].setChecked(True)
    rig.tab.ch_boxes[2].setChecked(True)
    rig.tab.points_combo.setCurrentIndex(4)
    assert not rig.tab.capture_button.isEnabled()
    assert "8 M is one channel only" in rig.tab.estimate_label.text()
    rig.worker.status_changed.emit(GREEN)            # registry re-enables scope controls: stays blocked
    assert not rig.tab.capture_button.isEnabled()
    rig.tab.ch_boxes[2].setChecked(False)
    assert rig.tab.capture_button.isEnabled()


def test_settings_edits_call_worker(rig):
    t = rig.tab
    t.vdiv_edits[1].setText("500m")
    t.vdiv_edits[1].editingFinished.emit()
    assert rig.applied == [{"ch1": {"scale": 0.5}}]
    t.sweep_combo.setCurrentText("normal")
    t.sweep_combo.activated.emit(t.sweep_combo.currentIndex())
    assert rig.applied[-1] == {"trigger": {"sweep": "normal"}}
    t.ch_boxes[2].click()
    assert rig.applied[-1] == {"ch2": {"enabled": True}}
    t.gen_on.click()
    assert rig.applied[-1] == {"gen": {"enabled": True}}
    assert len(rig.applied) == 4


def test_bad_number_not_sent(rig):
    rig.tab.vdiv_edits[1].setText("abc")
    rig.tab.vdiv_edits[1].editingFinished.emit()
    assert rig.applied == []
    assert "abc" in rig.win.statusBar().currentMessage()


def test_settings_read_populates(rig):
    rig.worker.settings_read.emit({":CHANnel1:SCALe": "2.000e-01", ":CHANnel2:DISPlay": "ON",
                                   ":TRIGger:EDGe:SLOPe": "FALLing", ":TIMebase:SCALe": "5e-4",
                                   ":DDS:TYPE": "SQUAre"})
    t = rig.tab
    assert t.vdiv_edits[1].text() == "200 mV"
    assert t.ch_boxes[2].isChecked()
    assert t.slope_combo.currentText() == "fall"
    assert t.timebase_edit.text() == "500 µs"
    assert t.shape_combo.currentText() == "square"
    assert rig.applied == []                         # populating never sends


def test_trigger_more_sends_mode(rig):
    rig.tab.send_trigger_mode("pulse", {"polarity": "positive", "width": "1u"})
    assert rig.applied[-1] == {"trigger_mode": {"mode": "pulse", "polarity": "positive", "width": 1e-6}}


def test_cancel_calls_worker_directly(rig):
    rig.tab.capture_button.click()
    assert rig.captures == [4000]
    assert rig.tab.cancel_button.text() == "Cancel"
    rig.worker.progress.emit(10, 100)
    assert rig.tab.progress.value() == 10
    rig.tab.cancel_button.click()
    assert "cancel" in rig.worker.calls
    rig.worker.capture_finished.emit(False, "cancelled")
    assert not rig.tab.progress.isVisibleTo(rig.tab)


def test_controls_disabled_when_locked(rig):
    rig.worker.status_changed.emit(AMBER)
    t = rig.tab
    assert not t.capture_button.isEnabled() and not t.live_button.isEnabled()
    assert not t.vdiv_edits[1].isEnabled() and not t.sweep_combo.isEnabled() and not t.gen_on.isEnabled()
    rig.worker.status_changed.emit(StatusView("green", "Free", None, True, None, "x (PID 5)"))
    assert t.capture_button.isEnabled() and not t.vdiv_edits[1].isEnabled()


def test_back_to_back_saves_in_order(rig, qtbot):
    import time
    lib = rig.tab.library
    orig = lib.save_capture
    delays = iter([0.3, 0.0])

    def slow(cap, **k):
        time.sleep(next(delays))
        return orig(cap, **k)
    lib.save_capture = slow
    got = []
    rig.tab.capture_saved.connect(lambda r: got.append(r.name))
    rig.tab.name_edit.setText("first")
    rig.worker.captured.emit(make_capture(), {}, False)
    rig.tab.name_edit.setText("second")
    rig.worker.captured.emit(make_capture(), {}, False)
    qtbot.waitUntil(lambda: len(got) == 2, timeout=5000)
    assert got == ["first", "second"]


def test_close_during_save_finishes_it(rig):
    import time
    lib = rig.tab.library
    orig = lib.save_capture

    def slow(cap, **k):
        time.sleep(0.5)
        return orig(cap, **k)
    lib.save_capture = slow
    rig.win.show()
    rig.worker.captured.emit(make_capture(), {}, False)
    rig.win.close()
    assert len(list((rig.win.config.captures_dir).glob("*.npz"))) == 1
    assert list(rig.win.config.captures_dir.glob("*.json"))


# ---- final review ----------------------------------------------------------------------

def test_unrelated_failure_keeps_the_capture_progress(rig):
    rig.tab.capture_button.click()
    rig.worker.progress.emit(10, 100)
    rig.worker.failed.emit("settings locked by x (PID 5)")      # e.g. an edit refused during the capture
    assert rig.tab.progress.isVisibleTo(rig.tab) and rig.tab.cancel_button.isVisibleTo(rig.tab)
    assert rig.tab.progress.value() == 10
    rig.worker.capture_finished.emit(False, "cancelled")
    assert not rig.tab.progress.isVisibleTo(rig.tab)


def test_capture_disabled_until_finished_and_saved(rig, qtbot):
    import threading
    gate = threading.Event()
    lib = rig.tab.library
    orig = lib.save_capture

    def slow(*a, **k):
        gate.wait(5)
        return orig(*a, **k)
    lib.save_capture = slow
    b = rig.tab.capture_button
    b.click()
    assert rig.captures == [4000] and not b.isEnabled()
    b.click()                                                  # a second click does nothing
    assert rig.captures == [4000]
    rig.worker.status_changed.emit(GREEN)                      # the registry must not re-enable it
    assert not b.isEnabled()
    rig.worker.captured.emit(make_capture(), {}, False)
    rig.worker.capture_finished.emit(True, "")
    assert not b.isEnabled()                                   # still saving
    with qtbot.waitSignal(rig.tab.capture_saved):
        gate.set()
    assert b.isEnabled()
    b.click()
    assert rig.captures == [4000, 4000]
    rig.worker.capture_finished.emit(False, "boom")            # a failed capture: usable again at once
    assert b.isEnabled() and not rig.tab.progress.isVisibleTo(rig.tab)


def test_capture_block_and_8m_block_combine(rig):
    rig.tab.ch_boxes[1].setChecked(True)
    rig.tab.ch_boxes[2].setChecked(True)
    rig.tab.points_combo.setCurrentIndex(4)                    # 8M, two channels: blocked
    rig.tab.ch_boxes[2].setChecked(False)
    rig.tab.capture_button.click()
    rig.tab.ch_boxes[2].setChecked(True)
    rig.tab.ch_boxes[2].setChecked(False)                      # 8M block lifted while capturing
    assert not rig.tab.capture_button.isEnabled()
    rig.worker.capture_finished.emit(False, "x")
    assert rig.tab.capture_button.isEnabled()


def test_live_paused_label(rig):
    t = rig.tab
    t.live_button.click()
    rig.worker.live_state.emit(False, "waiting for pytest")
    assert t.live_label.isVisibleTo(t) and t.live_label.text() == "Live paused (waiting for pytest)"
    rig.worker.live_state.emit(True, "")
    assert not t.live_label.isVisibleTo(t)
    rig.worker.live_state.emit(False, "scope not connected")
    assert t.live_label.text() == "Live paused (scope not connected)"
    t.live_button.click()                                      # Live off: nothing to explain
    assert not t.live_label.isVisibleTo(t)


def test_read_settings_button(rig):
    rig.worker.calls.clear()
    rig.tab.read_button.click()
    assert rig.worker.calls == ["read_settings"]


def test_setup_panel_reads_only_panel_keys(rig):
    """Every setting the panel shows is in PANEL_KEYS, so the small startup read fills all fields."""
    from metrideck.scope import PANEL_KEYS

    class Spy(dict):
        def __init__(self, *a):
            super().__init__(*a)
            self.asked = set()

        def __contains__(self, key):
            self.asked.add(key)
            return super().__contains__(key)

        def __getitem__(self, key):
            self.asked.add(key)
            return super().__getitem__(key)
    spy = Spy({k: "1" for k in PANEL_KEYS})
    rig.tab.populate(spy)
    assert spy.asked and spy.asked <= set(PANEL_KEYS)
    rig.tab.populate({":DDS:SWITch": "0"})              # or the window asks about the generator as it closes


def test_capture_controls_are_outside_the_scrolling_setup_panel(rig):
    from PySide6.QtWidgets import QScrollArea
    scroll = rig.tab.findChild(QScrollArea, "scopeSetupScroll")
    for w in (rig.tab.capture_button, rig.tab.live_button, rig.tab.points_combo, rig.tab.progress,
              rig.tab.cancel_button):
        assert not scroll.isAncestorOf(w)


def test_setup_panel_greyed_and_blank_until_the_first_read(qtbot, tmp_path):
    from metrideck.desk import capture_tab as ct
    worker = StubWorker()
    win = MainWindow(DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps"), worker)
    qtbot.addWidget(win)
    tab = win.capture_tab
    assert not tab.settings_box.isEnabled()
    assert tab.coupling_combos[1].currentIndex() == -1 and tab.sweep_combo.currentText() == ""
    assert "starts automatically" in tab.settings_state.text()       # service down at start
    worker.status_changed.emit(GREEN)
    assert tab.settings_state.text() == ct.READING
    worker.settings_read.emit({":TRIGger:SWEep": "AUTO", ":TRIGger:MODE": "PULSe"})
    assert tab.settings_box.isEnabled() and tab.sweep_combo.currentText() == "auto"
    assert tab.settings_state.text().startswith("Settings read from the scope at")
    assert tab.trigger_mode_label.text() == "pulse" and "switches the scope back to edge" in tab.trigger_warning.text()


def test_an_edit_says_it_is_being_sent_until_the_read_back(rig):
    from metrideck.desk import capture_tab as ct
    rig.tab.vdiv_edits[1].setText("1")
    rig.tab.vdiv_edits[1].editingFinished.emit()
    assert rig.tab.settings_state.text() == ct.SENDING
    rig.worker.settings_read.emit({":CHANnel1:SCALe": "1"})
    assert rig.tab.settings_state.text().startswith("Settings read")


def test_failed_capture_shows_advice_by_the_button_until_the_next_capture(rig):
    rig.tab.capture_button.click()
    rig.worker.capture_finished.emit(False, "no trigger within 5 s")
    assert not rig.tab.error_label.isHidden()
    assert "Sweep to auto" in rig.tab.error_label.text()
    rig.tab.capture_button.click()
    assert rig.tab.error_label.isHidden()
    rig.worker.capture_finished.emit(True, "")


def test_cancel_shows_cancelling(rig):
    rig.tab.capture_button.click()
    rig.worker.progress.emit(10, 100)
    rig.tab.cancel_button.click()
    assert not rig.tab.cancel_button.isEnabled() and rig.tab.cancel_button.text() == "Cancelling…"
    assert rig.tab.progress.format().startswith("Cancelling")
    assert rig.win.desk_status.text().startswith("Cancelling")
    rig.worker.progress.emit(20, 100)
    assert rig.win.desk_status.text().startswith("Cancelling")
    rig.worker.capture_finished.emit(False, "cancelled")
    assert rig.tab.error_label.text() == "Capture cancelled."
    rig.tab.capture_button.click()
    assert rig.tab.cancel_button.isEnabled() and rig.tab.cancel_button.text() == "Cancel"
    rig.worker.capture_finished.emit(True, "")


def test_trigger_dialog_has_a_form_per_mode(rig):
    from PySide6.QtWidgets import QComboBox, QLineEdit
    from metrideck.desk.capture_tab import TriggerModeDialog
    dlg = TriggerModeDialog()
    dlg.mode.setCurrentText("pulse")
    form = dlg.forms["pulse"]
    assert set(form) == {"source", "polarity", "when", "width", "level"}
    assert isinstance(form["when"], QComboBox) and isinstance(form["width"], QLineEdit)
    assert dlg.values() == {}                                        # everything kept
    form["when"].setCurrentIndex(form["when"].findData("greater"))
    form["source"].setCurrentIndex(form["source"].findData("2"))
    form["width"].setText("1u")
    assert dlg.values() == {"when": "greater", "source": "2", "width": "1u"}
    assert "Pulse width" in dlg.help.text()
    rig.tab.send_trigger_mode("pulse", dlg.values())
    assert rig.applied[-1] == {"trigger_mode": {"mode": "pulse", "when": "greater", "source": 2, "width": 1e-6}}
    dlg.mode.setCurrentText("slope_time")
    assert set(dlg.forms["slope_time"]) == {"source", "polarity", "when", "time", "high", "low"}


def test_messages_are_kept(rig):
    rig.worker.failed.emit("something went wrong")
    assert rig.win.messages[-1][1] == "something went wrong"
    dlg = rig.win.show_messages()
    assert "something went wrong" in dlg.findChild(__import__("PySide6.QtWidgets", fromlist=["x"]).QPlainTextEdit).toPlainText()
    dlg.close()


def test_read_settings_feedback_and_waiting_capture(rig):
    from metrideck.desk import capture_tab as ct
    rig.tab.read_button.click()
    assert rig.tab.settings_state.text() == ct.READING and not rig.tab.read_button.isEnabled()
    rig.win._apply_controls()                       # the registry must not switch it back on mid-read
    assert not rig.tab.read_button.isEnabled()
    rig.worker.settings_read.emit({})
    assert rig.tab.read_button.isEnabled() and rig.tab.settings_state.text().startswith("Settings read")
    rig.tab.capture_button.click()
    assert rig.tab.progress.format() == ct.WAITING
    rig.worker.progress.emit(5, 100)
    assert rig.tab.progress.format() == "%p%"
    rig.worker.capture_finished.emit(True, "")


def test_changed_value_flashes_and_differs(rig):
    from metrideck.desk import capture_tab as ct
    t = rig.tab
    t.vdiv_edits[1].setText("300 mV")
    t.vdiv_edits[1].editingFinished.emit()
    assert rig.applied[-1] == {"ch1": {"scale": pytest.approx(0.3)}}
    n = len(rig.applied)
    t.vdiv_edits[1].editingFinished.emit()          # unchanged: focus just moved on
    assert len(rig.applied) == n
    rig.worker.settings_read.emit({":CHANnel1:SCALe": "0.5"})
    edit = t.vdiv_edits[1]
    assert edit.lineEdit().styleSheet() == ct._DIFF_STYLE and "chose 500 mV" in edit.toolTip()
    assert edit.text() == "500 mV"
    assert [edit.itemText(i) for i in range(edit.count())][:3] == ["1 mV", "2 mV", "5 mV"]


def test_name_counts_up_and_cancel_is_not_an_error(rig, qtbot):
    assert rig.tab.name_edit.text() == "Capture 1"
    with qtbot.waitSignal(rig.tab.capture_saved):
        rig.worker.captured.emit(make_capture(), {}, False)
    assert rig.win.current_record.name == "Capture 1" and rig.tab.name_edit.text() == "Capture 2"
    rig.tab.capture_button.click()
    h = rig.tab.status_row.height()
    rig.worker.capture_finished.emit(False, "cancelled")
    assert rig.tab.error_label.styleSheet() == "" and rig.tab.status_row.height() == h
    assert rig.win.statusBar().currentMessage() in ("", "Capture cancelled.")


def test_trigger_dialog_opens_on_the_current_mode_and_can_go_back_to_edge(rig, monkeypatch):
    from PySide6.QtWidgets import QDialog
    from metrideck.desk.capture_tab import TriggerModeDialog
    dlg = TriggerModeDialog(current="runt")
    assert dlg.mode_name() == "runt"
    dlg.mode.setCurrentText(TriggerModeDialog.EDGE)
    assert dlg.mode_name() == "edge" and dlg.values() == {}
    monkeypatch.setattr(TriggerModeDialog, "exec", lambda self: (self.mode.setCurrentText(self.EDGE),
                                                                 QDialog.Accepted)[1])
    rig.tab._more()
    assert rig.applied[-1] == {"trigger_mode": {"mode": "edge"}}

def test_trigger_dialog_opens_on_edge_for_an_edge_trigger(rig):
    from metrideck.desk.capture_tab import TriggerModeDialog
    assert TriggerModeDialog(current="edge").mode_name() == "edge"
    assert TriggerModeDialog(current="pulse").mode_name() == "pulse"


def test_mouse_wheel_over_an_unfocused_combo_changes_nothing(rig):
    """Scrolling the panel past CH1 Coupling or the Points box never sends a setting to the scope."""
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import QApplication
    for combo in (rig.tab.coupling_combos[1], rig.tab.probe_combos[2], rig.tab.points_combo):
        combo.setCurrentIndex(0)
        before = len(rig.applied)
        ev = QWheelEvent(QPointF(5, 5), QPointF(5, 5), QPoint(0, 0), QPoint(0, -120), Qt.NoButton,
                         Qt.NoModifier, Qt.NoScrollPhase, False)
        QApplication.sendEvent(combo, ev)
        assert combo.currentIndex() == 0 and len(rig.applied) == before
        assert combo.focusPolicy() == Qt.StrongFocus


def test_generator_line_follows_the_output_box_at_once(rig):
    rig.tab.gen_on.setEnabled(True)
    rig.tab.gen_on.click()
    assert rig.tab.gen_state.text().startswith("Generator " + ("on" if rig.tab.gen_on.isChecked() else "off"))
    rig.tab.gen_on.click()
    assert rig.tab.gen_state.text().startswith("Generator " + ("on" if rig.tab.gen_on.isChecked() else "off"))


# ---- review round: the change, the read and the name -------------------------------------------

def test_a_capture_failure_is_not_reported_as_a_rejected_change(rig):
    """A capture that fails while a change is in flight says nothing about the change."""
    from metrideck.desk import capture_tab as ct
    t = rig.tab
    t.vdiv_edits[1].setText("1")
    t.vdiv_edits[1].editingFinished.emit()             # a change is sent
    assert t.settings_state.text() == ct.SENDING
    rig.worker.failed.emit("boom")                     # ... and a capture fails
    assert t.settings_state.text() == ct.SENDING       # the change is not reported as rejected
    assert t._pending                                   # and the value the user asked for is kept


def test_a_rejected_change_is_reported_in_the_panel(rig):
    t = rig.tab
    t.vdiv_edits[1].setText("1")
    t.vdiv_edits[1].editingFinished.emit()
    rig.worker.settings_failed.emit("settings locked by x (PID 5)")
    assert t.settings_state.text() == "⚠ The change was not applied: settings locked by x (PID 5)"
    assert t.settings_state.styleSheet() == colours.style("amber", True)
    assert not t._pending


def test_a_failed_automatic_read_does_not_stick_the_panel(qtbot, tmp_path):
    """The automatic first read can fail too: the panel must not stay on "Reading the settings…"."""
    from metrideck.desk import capture_tab as ct
    worker = StubWorker()
    win = MainWindow(DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps"), worker)
    qtbot.addWidget(win)
    tab = win.capture_tab
    worker.status_changed.emit(GREEN)                 # the automatic first read starts
    assert tab.settings_state.text() == ct.READING
    worker.failed.emit("lost connection to the scope service")
    assert tab.settings_state.text() != ct.READING
    assert "could not be read" in tab.settings_state.text()
    assert tab.settings_box.isEnabled()
    assert tab.read_button.isEnabled()


def test_a_failed_save_keeps_the_name(rig, qtbot):
    """The name counts up only after a capture was saved: a failed save keeps what was typed."""
    def boom(*a, **k):
        raise OSError("disk full")
    rig.tab.library.save_capture = boom
    rig.tab.name_edit.setText("run 007")
    rig.worker.captured.emit(make_capture(), {}, False)
    qtbot.waitUntil(lambda: bool(rig.tab.error_label.isVisible()) or "disk full" in
                    rig.win.statusBar().currentMessage(), timeout=5000)
    assert rig.tab.name_edit.text() == "run 007"
    assert "disk full" in rig.win.statusBar().currentMessage()


# ---- colour ------------------------------------------------------------------------------------

def _box(tab, title):
    return next(b for b in tab.findChildren(QGroupBox) if b.title() == title)


def test_group_titles_in_channel_colours(rig):
    def titles():
        return [_box(rig.tab, t).styleSheet() for t in ("CH1", "CH2", "Generator")]
    assert titles() == [f"QGroupBox::title {{ color: {c}; }}" for c in ("#f2c744", "#3fc1f5", "#e070d8")]
    rig.tab.apply_theme(False)
    assert titles() == [f"QGroupBox::title {{ color: {c}; }}" for c in ("#8a6500", "#00628c", "#8a2585")]


def test_generator_line_colour(rig):
    t = rig.tab
    t.gen_on.setChecked(True)
    t._show_gen()
    assert t.gen_state.styleSheet() == colours.style("gen", True)
    t.gen_on.setChecked(False)
    t._show_gen()
    assert t.gen_state.styleSheet() == "color: #9a9a9a;"
    t.apply_theme(False)
    assert t.gen_state.styleSheet() == "color: #5f5f5f;"


def test_warning_follows_theme_switch(rig):
    t = rig.tab
    rig.worker.settings_read.emit({":TRIGger:MODE": "PULSe"})
    assert t.trigger_warning.text().startswith("⚠ ")
    assert t.trigger_warning.styleSheet() == colours.style("amber", True)
    assert t.trigger_mode_label.styleSheet() == colours.style("amber", True)
    t.apply_theme(False)
    assert t.trigger_warning.styleSheet() == colours.style("amber", False)
    assert t.trigger_mode_label.styleSheet() == colours.style("amber", False)
    t.apply_theme(True)
    assert t.trigger_warning.styleSheet() == colours.style("amber", True)
    rig.worker.settings_read.emit({":TRIGger:MODE": "EDGE"})
    assert t.trigger_mode_label.styleSheet() == ""


def test_lock_and_error_labels_follow_theme(rig):
    t = rig.tab
    t.capture_button.click()
    rig.worker.capture_finished.emit(False, "boom")
    assert t.error_label.styleSheet() == colours.style("red", True)
    assert t.lock_label.styleSheet() == colours.style("amber", True)
    t.apply_theme(False)
    assert t.error_label.styleSheet() == colours.style("red", False)
    assert t.lock_label.styleSheet() == colours.style("amber", False)


def _left_pixel(button):
    img = button.grab().toImage()
    return img.pixelColor(6, img.height() // 2)


def test_capture_button_fill(rig, qtbot):
    from metrideck.desk import capture_tab as ct
    rig.win.show()
    qtbot.waitExposed(rig.win)
    b = rig.tab.capture_button
    assert b.isEnabled() and not b.isDefault()
    assert _left_pixel(b).name() == colours.CAPTURE_FILL
    b.setEnabled(False)
    px = _left_pixel(b)
    assert px.blue() - px.red() < 40                    # grey, not blue, while it can't be pressed
    b.setEnabled(True)
    assert _left_pixel(b).name() == colours.CAPTURE_FILL
    assert ":focus" in ct.capture_style(True) and colours.RING[True] in ct.capture_style(True)
    assert colours.RING[False] in ct.capture_style(False)
    rig.tab.apply_theme(False)
    assert b.styleSheet() == ct.capture_style(False)


def test_live_green_only_while_running(rig):
    from metrideck.desk import capture_tab as ct
    t, live = rig.tab, rig.tab.live_button
    live.setChecked(True)
    assert live.styleSheet() == ""                      # pressed, but no frame yet
    rig.worker.live_state.emit(True, "")
    assert live.styleSheet() == ct.live_style(True)
    rig.worker.live_state.emit(False, "waiting for pytest")
    assert live.styleSheet() == "" and t.live_label.text() == "Live paused (waiting for pytest)"
    rig.worker.live_state.emit(True, "")
    assert live.styleSheet() == ct.live_style(True)
    t.apply_theme(False)
    assert live.styleSheet() == ct.live_style(False)
    live.setChecked(False)
    assert live.styleSheet() == ""
    live.setChecked(True)
    assert live.styleSheet() == ""                      # the last run's frames don't make it green
    rig.worker.live_state.emit(True, "")
    assert live.styleSheet() == ct.live_style(False)


def test_live_button_keeps_its_size_when_it_turns_green(rig, qtbot):
    rig.win.show()
    qtbot.waitExposed(rig.win)
    live = rig.tab.live_button
    live.setChecked(True)
    qtbot.wait(10)
    off = live.geometry()
    rig.worker.live_state.emit(True, "")
    qtbot.wait(10)
    assert live.styleSheet() and live.geometry() == off
    rig.worker.live_state.emit(False, "waiting for pytest")
    qtbot.wait(10)
    assert live.geometry() == off


def test_diagnostics_excludes_untrusted_status_and_errors(rig):
    from PySide6.QtWidgets import QApplication
    holder = {"name": "secret-token C:/private", "pid": 987, "kind": "cli"}
    rig.worker.status_changed.emit(StatusView("amber", "secret-token", holder, False,
                                               "waiting for secret-token", None))
    rig.win._on_diagnostic_error("busy")
    rig.worker.failed.emit("scope busy: held by service notebook C:/private secret-token")
    rig.win.copy_diagnostics()
    copied = QApplication.clipboard().text()
    assert "Connection: busy" in copied
    assert "Last error category: busy" in copied
    assert "secret-token" not in copied and "C:/private" not in copied and "987" not in copied


def test_capture_phase_feedback_and_cancel_recovery(rig):
    rig.tab.capture_button.click()
    rig.tab._on_capture_stage("trigger")
    assert "trigger" in rig.tab.progress.format().lower()
    rig.worker.progress.emit(10, 100)
    assert rig.tab.progress.value() == 10
    rig.tab.cancel_button.click()
    rig.tab._on_capture_stage("busy")
    assert rig.tab.progress.format().startswith("Cancelling")
    rig.worker.capture_finished.emit(False, "cancelled")
    rig.tab.capture_button.click()
    assert len(rig.captures) == 2
    rig.worker.capture_finished.emit(False, "cancelled")


def test_save_current_live_frame_and_reject_old_session(rig, qtbot):
    tab = rig.tab
    tab.live_button.click()
    old = tab._live_session
    tab._on_live_frame(make_capture(), {"reference": "old"}, old)
    tab.live_button.click()
    tab.live_button.click()
    tab._on_live_frame(make_capture(), {"reference": "stale"}, old)
    assert not tab.save_frame_button.isEnabled()
    cap = make_capture()
    tab._on_live_frame(cap, {"reference": "current"}, tab._live_session)
    with qtbot.waitSignal(tab.capture_saved) as saved:
        tab.save_frame_button.click()
        assert not tab.save_frame_button.isEnabled()
    assert saved.args[0].settings == {"reference": "current"}
    assert rig.captures == []


def test_live_save_failure_keeps_frame_and_reports_error(rig, qtbot):
    tab = rig.tab
    tab.live_button.click()
    cap = make_capture()
    tab._on_live_frame(cap, {}, tab._live_session)
    def fail(*args, **kwargs):
        raise OSError("disk full")
    tab.library.save_capture = fail
    tab.save_frame_button.click()
    qtbot.waitUntil(lambda: "disk full" in rig.win.statusBar().currentMessage())
    assert tab._current_live[0] is cap
    assert tab.save_frame_button.isEnabled()


def test_manual_save_leaves_newer_live_frame_displayed(rig, qtbot):
    tab = rig.tab
    tab.live_button.click()
    tab.capture_button.click()
    tab._on_live_frame(make_capture(), {}, tab._live_session)
    assert not tab.save_frame_button.isEnabled()

    newer = make_capture(freq=2000)
    with qtbot.waitSignal(tab.capture_saved):
        tab._on_captured(make_capture(), {}, False)
        tab._on_capture_finished(True, "")
        tab._on_live_frame(newer, {"reference": "newer"}, tab._live_session)
        assert not tab.save_frame_button.isEnabled()
    assert tab._current_live[0] is newer
    assert tab.view.title().startswith("Live")
    assert tab.save_frame_button.isEnabled()


# ---- math: the page keeps its setup and saves it with every capture ---------------------------------------

MUL = {"id": "M1", "expr": {"op": "mul", "args": [{"ch": 1}, {"ch": 2}]}}


def test_capture_saves_device_math(qtbot, tmp_path):
    worker = StubWorker()
    win = MainWindow(DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps",
                                math={"hantek": [MUL]}), worker)
    qtbot.addWidget(win)
    tab = win.capture_tab
    worker.status_changed.emit(GREEN)
    worker.settings_read.emit({})
    assert tab.view.math() == [MUL]
    with qtbot.waitSignal(tab.capture_saved) as saved:
        worker.captured.emit(make_capture(), {}, False)
    assert saved.args[0].math == [MUL]
    assert tab.last_capture_math == [MUL]
    tab.live_button.click()
    tab._on_live_frame(make_capture(), {"reference": "live"}, tab._live_session)
    with qtbot.waitSignal(tab.capture_saved) as live:
        tab.save_frame_button.click()
    assert live.args[0].math == [MUL]


def _hantek_with_live_frame(qtbot, tmp_path, math=None):
    worker = StubWorker()
    win = MainWindow(DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps",
                                math={"hantek": math or []}), worker)
    qtbot.addWidget(win)
    worker.status_changed.emit(GREEN)
    worker.settings_read.emit({})
    return win, worker


def test_math_edit_during_live_save_lands_on_the_frame_still_shown(qtbot, tmp_path, monkeypatch):
    import threading
    win, worker = _hantek_with_live_frame(qtbot, tmp_path)
    tab = win.capture_tab
    release = threading.Event()
    real = tab.library.save_capture

    def held(*a, **k):
        release.wait(10)
        return real(*a, **k)

    monkeypatch.setattr(tab.library, "save_capture", held)
    tab.live_button.click()
    tab._on_live_frame(make_capture(), {}, tab._live_session)
    try:
        tab.save_frame_button.click()
        new = [MUL]
        tab.view.set_math(new)
        tab.view.math_changed.emit(new)
    finally:
        release.set()
    with qtbot.waitSignal(tab.capture_saved, timeout=10000):
        pass
    rec, = tab.library.list_captures()
    assert rec.math == [MUL]                    # the frame is still on show: the edit reached its record


def test_math_edit_after_a_newer_live_frame_does_not_reach_the_old_save(qtbot, tmp_path, monkeypatch):
    import threading
    win, worker = _hantek_with_live_frame(qtbot, tmp_path)
    tab = win.capture_tab
    release = threading.Event()
    real = tab.library.save_capture
    monkeypatch.setattr(tab.library, "save_capture", lambda *a, **k: (release.wait(10), real(*a, **k))[1])
    tab.live_button.click()
    tab._on_live_frame(make_capture(), {}, tab._live_session)
    try:
        tab.save_frame_button.click()
        tab._on_live_frame(make_capture(), {}, tab._live_session)     # a newer frame replaces it on screen
        tab.view.set_math([MUL])
        tab.view.math_changed.emit([MUL])
    finally:
        release.set()
    with qtbot.waitSignal(tab.capture_saved, timeout=10000):
        pass
    rec, = tab.library.list_captures()
    assert rec.math == []


def test_math_not_saved_shows_in_the_page_error_line(qtbot, tmp_path):
    win, worker = _hantek_with_live_frame(qtbot, tmp_path)
    tab = win.capture_tab
    with qtbot.waitSignal(tab.capture_saved):
        worker.captured.emit(make_capture(), {}, False)

    def locked(*a, **k):
        raise OSError("locked")

    tab.library.set_math = locked
    tab.view.set_math([MUL])
    tab.view.math_changed.emit([MUL])
    assert tab.error_label.text().startswith("Math not saved to ") and tab.error_label.text().endswith("locked")
    assert not tab.error_label.isHidden()
    assert win.device_math.get("hantek") == [MUL]


def test_math_edit_on_a_frame_is_applied_when_its_save_lands_after_a_newer_frame(qtbot, tmp_path, monkeypatch):
    import threading
    win, worker = _hantek_with_live_frame(qtbot, tmp_path)
    tab = win.capture_tab
    release = threading.Event()
    real = tab.library.save_capture
    monkeypatch.setattr(tab.library, "save_capture", lambda *a, **k: (release.wait(10), real(*a, **k))[1])
    tab.live_button.click()
    tab._on_live_frame(make_capture(), {}, tab._live_session)       # frame A is shown
    try:
        tab.save_frame_button.click()
        tab.view.set_math([MUL])                                    # the edit is made on A ...
        tab.view.math_changed.emit([MUL])
        tab._on_live_frame(make_capture(), {}, tab._live_session)   # ... then frame B replaces it on screen
    finally:
        release.set()
    with qtbot.waitSignal(tab.capture_saved, timeout=10000):
        pass
    rec, = tab.library.list_captures()
    assert rec.math == [MUL]                                        # A's own save still got it


def test_math_edit_with_nothing_shown_does_not_follow_a_save_that_ends_off_screen(qtbot, tmp_path, monkeypatch):
    import threading
    win, worker = _hantek_with_live_frame(qtbot, tmp_path)
    tab = win.capture_tab
    release = threading.Event()
    real = tab.library.save_capture
    monkeypatch.setattr(tab.library, "save_capture", lambda *a, **k: (release.wait(10), real(*a, **k))[1])
    try:
        worker.captured.emit(make_capture(), {}, False)             # a first capture; its save is held
        tab.view.set_math([MUL])                                    # edited with an empty plot
        tab.view.math_changed.emit([MUL])
        tab.live_button.click()
        tab._on_live_frame(make_capture(), {}, tab._live_session)   # a Live frame takes the plot
    finally:
        release.set()
    with qtbot.waitSignal(tab.capture_saved, timeout=10000):
        pass
    rec, = tab.library.list_captures()
    assert rec.math == []                                           # never shown: the edit only changed the setup
    assert win.device_math.get("hantek") == [MUL]


def test_controls_toggle_collapses_and_restores_right_inspector(rig, qtbot):
    rig.win.resize(1280, 800)
    rig.win.show()
    qtbot.waitExposed(rig.win)
    tab = rig.tab
    # Option B: waveform canvas on left (index 0), controls inspector on right (index 1).
    assert tab.splitter.widget(0).isAncestorOf(tab.view)
    assert tab.controls_toggle.text() == "Hide controls"
    assert not tab.splitter.widget(1).isHidden()

    tab.controls_toggle.click()
    assert tab.controls_toggle.text() == "Show controls"
    assert tab.splitter.widget(1).isHidden()

    tab.controls_toggle.click()
    assert tab.controls_toggle.text() == "Hide controls"
    assert not tab.splitter.widget(1).isHidden()


def test_waveform_view_quick_stats_shows_measurements_and_hides_on_clear(rig):
    view = rig.tab.view
    assert view._stats_label.isHidden()
    cap = make_capture(freq=1000)
    view.show_capture(cap)
    assert not view._stats_label.isHidden()
    text = view._stats_label.text()
    assert "CH1" in text and "Vpp" in text and "rms" in text
    view.clear()
    assert view._stats_label.isHidden()
