"""The page of a LAN scope says what is true of the scope, and acts on that scope: K10, K74 to K76, K84 and K97."""
import threading

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QThreadPool, Qt  # noqa: E402
from PySide6.QtWidgets import QMessageBox  # noqa: E402

from metrideck.config import DeviceMath  # noqa: E402
from metrideck.records.library import Library  # noqa: E402
from metrideck.desk import scpi_scope_panel, setup_form  # noqa: E402
from metrideck.desk.plot import WaveformView  # noqa: E402
from metrideck.desk.scpi_scope_panel import ScpiScopePanel  # noqa: E402
from metrideck.errors import ScopeTimeout  # noqa: E402
from metrideck.instruments.registry import InstrumentConfig, add_instrument  # noqa: E402
from metrideck.instruments.scpi_scopes.hantek_2xx2 import FakeHantek2xx2, Hantek2xx2  # noqa: E402
from metrideck.instruments.scpi_scopes.rigol_dho import FakeRigolDHO, RigolDHO  # noqa: E402
from metrideck.instruments.scpi_scopes.siglent_hd import FakeSiglentHD, SiglentHD  # noqa: E402
from metrideck.service.client import RemoteScpiTransport  # noqa: E402
from metrideck.service.server import ScopeService  # noqa: E402
from metrideck.transport import FakeScpiTransport  # noqa: E402

from .conftest import make_capture  # noqa: E402
from .test_window import made  # noqa: E402, F401 - the fixture

ADDRESS = "tcp://192.0.2.88:5025"


@pytest.fixture
def page(qtbot, tmp_path):
    """`page(make, handler)`: the panel, its simulator and what was sent."""
    panels = []

    def make(kind="siglent", wrap=None):
        sim = {"siglent": FakeSiglentHD, "rigol": FakeRigolDHO, "handheld": FakeHantek2xx2}[kind](points=1000)
        link = FakeScpiTransport(sim.handle if wrap is None else wrap(sim))
        driver = {"siglent": SiglentHD, "rigol": RigolDHO, "handheld": Hantek2xx2}[kind](link)
        model = {"siglent": "siglent-sds800x-hd", "rigol": "rigol-dho800", "handheld": "hantek-2xx2"}[kind]
        where = {"port": "COM7"} if kind == "handheld" else {"address": ADDRESS}
        panel = ScpiScopePanel(InstrumentConfig("bench", model, **where), Library(tmp_path / "lib"), driver=driver)
        panel.said = []
        panel.message.connect(panel.said.append)
        qtbot.addWidget(panel)
        panels.append(panel)
        return panel, sim, link

    yield make
    for panel in panels:
        panel.shutdown()
    assert QThreadPool.globalInstance().waitForDone(5000)


def idle(qtbot, panel):
    qtbot.waitUntil(lambda: not panel.saves_pending() and not panel._op_queue, timeout=5000)


def leave(field, text=None):
    if text is not None:
        field.setText(text)
    field.editingFinished.emit() if not hasattr(field, "lineEdit") else field.lineEdit().editingFinished.emit()


# ---- the fields

@pytest.mark.parametrize("kind", ["siglent", "rigol", "handheld"])
def test_values_as_they_are_shown_are_taken(page, qtbot, kind):
    panel, sim, _link = page(kind)
    leave(panel.vdiv_edits[1], "500 mV")
    leave(panel.offset_edits[1], "-250 mV")
    leave(panel.timebase_edit, "200 µs")
    leave(panel.trig_level, "1.5 V")
    idle(qtbot, panel)
    assert (sim.ch_state[1]["vdiv"], sim.ch_state[1]["offset"], sim.timebase, sim.trig_level) == (0.5, -0.25, 2e-4, 1.5)
    assert panel.said == []


def test_leaving_a_field_unchanged_sends_nothing(page, qtbot):
    panel, _sim, link = page()
    fields = [*panel.vdiv_edits.values(), *panel.offset_edits.values(), panel.timebase_edit, panel.trig_level]
    for field in fields:
        leave(field)
    panel.request_read_settings()
    idle(qtbot, panel)
    link.commands.clear()
    for field in fields:
        leave(field)
    idle(qtbot, panel)
    assert link.commands == []


def test_a_value_that_failed_can_be_sent_again(page, qtbot):
    fail = [True]

    def wrap(sim):
        def handler(cmd):
            if fail and cmd.startswith(":CHANnel1:SCALe "):
                fail.pop()
                raise ScopeTimeout("no answer")
            return sim.handle(cmd)
        return handler

    panel, sim, _link = page(wrap=wrap)
    leave(panel.vdiv_edits[1], "2 V")
    idle(qtbot, panel)
    assert panel._status_label.text() == "Error" and "no answer" in panel._status_label.toolTip()
    leave(panel.vdiv_edits[1])
    idle(qtbot, panel)
    assert sim.ch_state[1]["vdiv"] == 2 and panel._status_label.toolTip() == ""
    leave(panel.vdiv_edits[1], "two")
    assert "V/div" in panel.said[-1]


@pytest.mark.parametrize("kind, slope", [("siglent", "ALTernate"), ("rigol", "RFAL")])
def test_what_the_scope_is_set_to_is_shown_also_if_it_is_not_a_choice(page, qtbot, kind, slope):
    panel, sim, link = page(kind)
    sim.trig_slope, sim.mdepth, sim.ch_state[1]["probe"], sim.trig_source = slope, "7M", 20.0, "EXT"
    panel.request_read_settings()
    idle(qtbot, panel)
    assert [w.currentText() for w in (panel.trig_slope, panel.mdepth_combo, panel.probe_combos[1], panel.trig_source)] \
        == ["Alternate", "7M", "20x", "EXT"]
    link.commands.clear()
    panel.trig_slope.activated.emit(panel.trig_slope.currentIndex())        # and it can be chosen
    idle(qtbot, panel)
    assert link.commands == [f":TRIG{'ger' if kind == 'siglent' else ''}:EDGE:SLOP{'e' if kind == 'siglent' else ''} {slope}"]


def test_a_handheld_offers_only_what_it_has(page, qtbot):
    panel, sim, link = page("handheld")
    choices = lambda box: [box.itemText(i) for i in range(box.count())]     # noqa: E731
    assert choices(panel.depth_combo) == ["Full record"] and choices(panel.mdepth_combo) == ["3072"]
    assert choices(panel.probe_combos[1]) == ["1x", "10x", "100x", "1000x"] and list(panel.ch_boxes) == [1, 2]
    assert panel.settings_state.text() == "COM7"
    panel.request_capture()
    idle(qtbot, panel)
    assert panel.said == [] and sorted(panel.last_capture.traces) == [1, 2]
    leave(panel.vdiv_edits[1], "300 mV")                    # not one of its steps
    idle(qtbot, panel)
    assert "nearest is 200 mV" in panel.said[-1] and sim.ch_state[1]["vdiv"] == 1.0
    sim.mode = "DMM"
    panel.live_button.setChecked(True)
    idle(qtbot, panel)
    assert "multimeter is selected" in panel.said[-1] and not panel.live_button.isChecked()
    panel.run_button.click()                                # the way back to the scope
    idle(qtbot, panel)
    assert sim.mode == "SCOP" and sim.unknown == []


def test_the_name_of_a_handheld_fits_on_its_chip_and_is_said_once(page, qtbot):
    from metrideck.desk.strip import chip_text
    panel, sim, _link = page("handheld")
    shown, full = chip_text(panel._display_name, "COM7")
    assert shown == full == "Hantek 2C/2D (hantek2xx2-fw) · COM7"
    sim.mode = "DMM"
    panel.request_capture()
    idle(qtbot, panel)
    assert panel.said[-1].count(panel._display_name) == 1 and "with Run" in panel.said[-1]


def pick(box, text):
    box.setCurrentText(text)
    box.activated.emit(box.currentIndex())


def test_a_choice_that_the_scope_refuses_is_not_shown_as_its_setting(page, qtbot):
    panel, sim, _link = page("handheld")
    panel.ch_boxes[2].setChecked(False)
    idle(qtbot, panel)
    assert not sim.ch_state[2]["on"] and panel.said == []
    pick(panel.trig_source, "CH2")                          # which is off
    idle(qtbot, panel)
    assert panel.trig_source.currentText() == "CH1" and "has to be on" in panel.said[-1]
    panel.ch_boxes[1].setChecked(False)                     # one channel is always on
    idle(qtbot, panel)
    assert panel.ch_boxes[1].isChecked() and sim.ch_state[1]["on"] and "always on" in panel.said[-1]


def test_the_controls_follow_a_handheld_that_changes_one_setting_with_another(page, qtbot):
    panel, sim, _link = page("handheld")
    leave(panel.offset_edits[1], "1 V")
    leave(panel.vdiv_edits[1], "2 V")
    idle(qtbot, panel)
    assert panel.offset_edits[1].text() == "2 V" and sim.ch_state[1]["offset"] == 2
    pick(panel.probe_combos[1], "10x")
    idle(qtbot, panel)
    assert (panel.vdiv_edits[1].text(), panel.offset_edits[1].text()) == ("20 V", "20 V")
    panel.ch_boxes[1].setChecked(False)
    idle(qtbot, panel)
    assert panel.trig_source.currentText() == "CH2" and panel.said == []


@pytest.mark.parametrize("kind", ["siglent", "rigol", "handheld"])
def test_a_refused_tick_and_list_go_back(page, qtbot, kind):
    refuse = []

    def wrap(sim):
        def handler(cmd):
            if refuse:
                raise ScopeTimeout("no answer")
            return sim.handle(cmd)
        return handler

    panel, _sim, _link = page(kind, wrap=wrap)
    pick(panel.coupling_combos[1], "AC")
    idle(qtbot, panel)
    refuse.append(True)
    pick(panel.coupling_combos[1], "GND")
    panel.ch_boxes[2].setChecked(False)
    idle(qtbot, panel)
    assert panel.coupling_combos[1].currentText() == "AC" and panel.ch_boxes[2].isChecked()


@pytest.mark.parametrize("kind", ["siglent", "rigol", "handheld"])
def test_the_controls_follow_what_the_scope_changes_by_itself(page, qtbot, kind):
    panel, sim, _link = page(kind)
    leave(panel.timebase_edit, "2 ms")
    sim.ch_state[1]["vdiv"] = 2.0
    panel.auto_button.click()
    idle(qtbot, panel)
    assert (panel.timebase_edit.text(), panel.vdiv_edits[1].text()) == (setup_form.show(sim.timebase, "s"), "2 V")
    sim.ch_state[1]["vdiv"] = 5.0
    pick(panel.probe_combos[1], "10x")
    idle(qtbot, panel)
    assert panel.vdiv_edits[1].text() != "2 V" and panel.probe_combos[1].currentText() == "10x"
    sim.ch_state[1]["offset"] = 1.0                         # turned at the scope
    panel.vdiv_edits[1].setText("20")                       # and somebody is typing
    panel.request_capture()
    idle(qtbot, panel)
    assert panel.offset_edits[1].text() == "1 V" and panel.vdiv_edits[1].text() == "20"


def test_the_depth_is_found_in_the_words_of_the_scope(page):
    panel, _sim, _link = page("rigol")
    listed = [panel.mdepth_combo.itemText(i) for i in range(panel.mdepth_combo.count())]
    assert panel._listed_depth("1.0000E+04") == "10k" and "10k" in listed
    assert panel._listed_depth("10K") == "10k" and panel._listed_depth("1Mpts") == next(t for t in listed if t.upper() == "1M")


# ---- Live

def test_live_shows_and_saves_the_settings_of_the_frame(page, qtbot):
    panel, sim, _link = page()
    saved = []
    panel.capture_saved.connect(saved.append)
    panel.live_button.setChecked(True)
    qtbot.waitUntil(lambda: panel.last_capture is not None, timeout=5000)
    assert panel.view.title().startswith("Live (not saved)")
    sim.ch_state[1]["coupling"] = "AC"                      # turned at the scope
    qtbot.waitUntil(lambda: panel.last_capture_settings[":CHANnel1:COUPling"] == "AC", timeout=5000)
    panel.stop_live()
    idle(qtbot, panel)
    panel.save_frame_button.click()
    qtbot.waitUntil(lambda: len(saved) == 1, timeout=5000)
    assert saved[0].settings[":CHANnel1:COUPling"] == "AC"
    assert "not saved" not in panel.view.title()


def test_live_goes_on_without_settings_and_reads_them_again(page, qtbot):
    broken = [True]

    def wrap(sim):
        def handler(cmd):
            if broken and "EDGE" in cmd.upper():
                raise ScopeTimeout("settings timed out")
            return sim.handle(cmd)
        return handler

    panel, _sim, _link = page(wrap=wrap)
    panel.live_button.setChecked(True)
    qtbot.waitUntil(lambda: panel.last_capture is not None, timeout=5000)
    assert "settings timed out" in panel.last_capture_settings["Settings not read"] and panel.live_button.isChecked()
    broken.clear()
    qtbot.waitUntil(lambda: ":TRIGger:EDGE:LEVel" in panel.last_capture_settings, timeout=5000)


def frames_of(panel):
    shown, show = [], panel._present_capture
    panel._present_capture = lambda *a, **k: (shown.append(a[0]), show(*a, **k))
    return shown


@pytest.mark.parametrize("kind", ["handheld", "siglent", "rigol"])
def test_live_goes_on_as_soon_as_the_scope_is_ready(page, qtbot, monkeypatch, kind):
    monkeypatch.setattr(scpi_scope_panel, "_LIVE_INTERVAL_MS", 60_000)
    panel, sim, _link = page(kind)
    for ch in sim.ch_state:
        sim.ch_state[ch]["on"] = ch == 1
    shown = frames_of(panel)
    panel.live_button.setChecked(True)
    qtbot.waitUntil(lambda: len(shown) >= 5, timeout=5000)
    panel.stop_live()
    idle(qtbot, panel)
    n = len(shown)
    qtbot.wait(150)
    assert len(shown) == n and not panel._live_timer.isActive()


@pytest.mark.parametrize("kind", ["handheld", "siglent", "rigol"])
def test_live_of_a_stopped_scope_takes_its_time(page, qtbot, monkeypatch, kind):
    monkeypatch.setattr(scpi_scope_panel, "_LIVE_INTERVAL_MS", 60_000)
    panel, sim, _link = page(kind)
    sim.running = False
    shown = frames_of(panel)
    panel.live_button.setChecked(True)
    qtbot.waitUntil(lambda: len(shown) == 1, timeout=5000)
    qtbot.wait(150)
    assert len(shown) == 1 and panel._live_timer.isActive()


def test_live_goes_on_if_something_else_was_being_done_when_it_started(page, qtbot):
    panel, _sim, _link = page("handheld")
    shown = frames_of(panel)
    panel.request_read_settings()
    panel.live_button.setChecked(True)
    qtbot.waitUntil(lambda: len(shown) >= 2, timeout=5000)


def test_the_remote_mode_lasts_as_long_as_live(page, qtbot):
    panel, sim, link = page("handheld")
    assert not panel.remote_box.isHidden() and not panel.remote_box.isChecked()
    shown = frames_of(panel)
    panel.live_button.setChecked(True)
    qtbot.waitUntil(lambda: len(shown) >= 2, timeout=5000)
    assert not [c for c in link.commands if "SYST:REM" in c]
    panel.remote_box.setChecked(True)
    qtbot.waitUntil(lambda: sim.remote, timeout=5000)
    panel.remote_box.setChecked(False)
    qtbot.waitUntil(lambda: not sim.remote, timeout=5000)
    panel.remote_box.setChecked(True)
    qtbot.waitUntil(lambda: sim.remote, timeout=5000)
    panel.live_button.setChecked(False)
    qtbot.waitUntil(lambda: not sim.remote, timeout=5000)
    assert panel.remote_box.isChecked()                     # for the next time
    panel.live_button.setChecked(True)
    qtbot.waitUntil(lambda: sim.remote, timeout=5000)
    panel.request_capture()                                 # ends Live
    qtbot.waitUntil(lambda: not sim.remote, timeout=5000)


def test_live_goes_on_without_a_remote_mode_that_is_refused(page, qtbot):
    def wrap(sim):
        return lambda cmd: '-113,"Undefined header"' if "SYST:REM" in cmd else sim.handle(cmd)

    panel, _sim, _link = page("handheld", wrap)
    shown = frames_of(panel)
    panel.remote_box.setChecked(True)
    panel.live_button.setChecked(True)
    qtbot.waitUntil(lambda: len(shown) >= 3, timeout=5000)
    assert panel.live_button.isChecked() and not panel.remote_box.isChecked()
    assert len([m for m in panel.said if "remote mode" in m]) == 1


def test_only_the_handheld_has_a_remote_mode(page):
    assert page("siglent")[0].remote_box.isHidden() and page("rigol")[0].remote_box.isHidden()


def test_a_setting_gets_its_turn_during_live(page, qtbot):
    panel, sim, _link = page("handheld")
    shown = frames_of(panel)
    panel.live_button.setChecked(True)
    qtbot.waitUntil(lambda: len(shown) >= 3, timeout=5000)
    leave(panel.vdiv_edits[1], "2 V")
    qtbot.waitUntil(lambda: sim.ch_state[1]["vdiv"] == 2.0 and shown[-1].ch1.vdiv == 2.0, timeout=5000)
    assert panel.live_button.isChecked()


def test_capture_all_ends_live_and_counts_as_a_capture(page, qtbot):
    go = threading.Event()

    def wrap(sim):
        def handler(cmd):
            if cmd.upper() == ":WAVEFORM:DATA?":
                go.wait(5)
            return sim.handle(cmd)
        return handler

    panel, _sim, _link = page(wrap=wrap)
    done = []
    panel.bench_capture_done.connect(lambda *a: done.append(a))
    panel.live_button.setChecked(True)
    panel.request_bench_capture("t1", {"id": "g1"})
    assert panel.capture_in_progress() and not panel.live_button.isChecked()
    go.set()
    qtbot.waitUntil(lambda: len(done) == 1, timeout=5000)
    assert not panel.capture_in_progress()


# ---- the plot

@pytest.mark.parametrize("driver", [FakeSiglentHD, FakeRigolDHO])
@pytest.mark.parametrize("source", ["CH1", "CH3"])
def test_the_trigger_level_is_drawn(qtbot, driver, source):
    scope = driver.create_driver(channel_count=4, points=1000)
    scope.set_channel(3, enabled=True)
    scope.set_trigger(source=source, level=0.5)
    cap, st = scope.capture_with_settings()
    view = WaveformView()
    qtbot.addWidget(view)
    view.show()
    view.set_capture_info("x", cap, st)
    view.show_capture(cap)
    assert view.level_marker.isVisible() and view.level_marker.value() == 0.5
    view.set_capture_info("x", cap, {**st, ":TRIGger:TYPE": "PULSe"})
    view.show_capture(cap)
    assert not view.level_marker.isVisible()


def test_the_statistics_of_a_hidden_channel_go_with_it(qtbot):
    view = WaveformView()
    qtbot.addWidget(view)
    cap = make_capture()
    view.set_capture_info("x", cap, {})
    view.show_capture(cap)
    assert "CH1" in view._stats_label.text() and "CH2" in view._stats_label.text()
    view.channel_buttons[1].click()
    assert "CH1" not in view._stats_label.text() and "CH2" in view._stats_label.text()
    view.channel_buttons[2].click()
    assert view._stats_label.isHidden()
    view.channel_buttons[1].click()
    assert "CH1" in view._stats_label.text()


# ---- another program holds it

def test_ask_and_override_reach_the_scope_that_is_shown(made, qtbot, monkeypatch):  # noqa: F811
    from metrideck.service.launch import service_dir

    win, worker, _cfg = made
    sim = FakeSiglentHD(points=1000)
    add_instrument("siglent-sds800x-hd", address=ADDRESS, id="bench")
    win.instruments_page.reload()
    win.instruments_page.select("bench")
    said, asked = [], []
    win._scope_panel().message.connect(said.append)
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **k: asked.append(a[2]) or QMessageBox.StandardButton.Yes))
    service = ScopeService(lambda _sn, _t: FakeScpiTransport(lambda _c: "Hantek,DSO2D15,0,3.0"),
                           endpoint_dir=service_dir(), idle_s=60.0,
                           instruments=[InstrumentConfig("bench", "siglent-sds800x-hd", address=ADDRESS)],
                           open_fluke_link=lambda cfg: FakeScpiTransport(sim.handle, resource_name=cfg.endpoint))
    service.start()
    script = RemoteScpiTransport.connect(service.endpoint, "bench", name="script")
    broker = service._slots["bench"].broker
    try:
        hold = script.hold()
        hold.__enter__()
        assert broker.holder is not None
        win._on_ask_release()
        qtbot.waitUntil(lambda: any("doesn't respond to release requests" in m for m in said), timeout=5000)
        win._on_override()
        qtbot.waitUntil(lambda: broker.holder is None, timeout=5000)
        assert "take the scope" in asked[0]
    finally:
        script.close()
        service.stop()
    assert not {"ask_release", "override"} & set(worker.calls)


# ---- the generator of the Hantek

def _answer(monkeypatch, *answers):
    asked, left = [], list(answers)

    def question(*a, **_k):
        asked.append(a[2])
        return left.pop(0)

    monkeypatch.setattr(QMessageBox, "question", staticmethod(question))
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **_k: asked.append(a[2])))
    return asked


ON = {":DDS:SWITch": "1", ":DDS:TYPE": "SINE", ":DDS:FREQ": "1000", ":DDS:AMP": "2"}
Btn = QMessageBox.StandardButton


def test_a_generator_that_could_not_be_switched_off_is_not_shown_as_off(made):  # noqa: F811
    win, worker, _cfg = made
    tab = win.capture_tab
    worker.settings_read.emit(ON)
    tab.gen_on.click()
    worker.settings_failed.emit("scope not connected")
    assert tab.gen_on.isChecked() and "may be on" in tab.gen_state.text() and tab.generator_may_be_on()
    worker.settings_read.emit({":DDS:SWITch": "0"})
    assert not tab.gen_on.isChecked() and tab.gen_state.text() == "Generator off" and not tab.generator_may_be_on()


def test_a_list_goes_back_to_what_the_scope_has(made):  # noqa: F811
    win, worker, _cfg = made
    tab = win.capture_tab
    worker.settings_read.emit({**ON, ":CHANnel1:COUPling": "DC"})
    box = tab.coupling_combos[1]
    box.setCurrentText("AC")
    box.activated.emit(box.currentIndex())
    worker.settings_failed.emit("refused")
    assert box.currentText() == "DC" and tab.generator_may_be_on()
    worker.settings_read.emit({":DDS:SWITch": "0"})             # the window closes without a question


def test_closing_asks_while_the_generator_is_on(made, qtbot, monkeypatch):  # noqa: F811
    win, worker, _cfg = made
    win.show()
    worker.settings_read.emit(ON)
    asked = _answer(monkeypatch, Btn.Cancel, Btn.Yes)
    win.close()
    assert win.isVisible() and "generator of the Hantek is on" in asked[0]
    worker.calls.clear()
    win.close()                                                 # Yes: off first, and closed once the scope says so
    qtbot.wait(300)
    assert win.isVisible() and worker.calls.count("apply_settings") == 1 and "shutdown" not in worker.calls
    worker.settings_read.emit({**ON, ":DDS:SWITch": "0"})
    qtbot.waitUntil(lambda: not win.isVisible(), timeout=5000)
    assert len(asked) == 2


def test_closing_leaves_the_generator_on_if_asked_to(made, monkeypatch):  # noqa: F811
    win, worker, _cfg = made
    win.show()
    worker.settings_read.emit(ON)
    asked = _answer(monkeypatch, Btn.No)
    win.close()
    assert not win.isVisible() and len(asked) == 1 and "apply_settings" not in worker.calls


def test_the_window_stays_if_the_generator_does_not_go_off(made, qtbot, monkeypatch):  # noqa: F811
    win, worker, _cfg = made
    win.show()
    worker.settings_read.emit(ON)
    asked = _answer(monkeypatch, Btn.Yes, Btn.No)
    win.close()
    worker.settings_failed.emit("scope not connected")
    qtbot.waitUntil(lambda: len(asked) == 2, timeout=5000)
    assert "could not be confirmed off" in asked[1] and win.isVisible()
    win.close()
    assert not win.isVisible()


def test_closing_does_not_ask_while_the_generator_is_off(made, monkeypatch):  # noqa: F811
    win, worker, _cfg = made
    win.show()
    worker.settings_read.emit({**ON, ":DDS:SWITch": "0"})
    asked = _answer(monkeypatch)
    win.close()
    assert not win.isVisible() and asked == []


# ---- nothing is shown as a setting of the scope before it was read

def test_the_controls_are_empty_until_the_scope_is_read_and_opening_the_page_reads_it(page, qtbot):
    panel, sim, _link = page()
    sim.ch_state[1].update(vdiv=5.0, coupling="AC", probe=10.0)
    fields = [*panel.vdiv_edits.values(), *panel.offset_edits.values(), panel.timebase_edit, panel.trig_level]
    lists = [*panel.coupling_combos.values(), *panel.probe_combos.values(), panel.mdepth_combo,
             panel.trig_source, panel.trig_slope, panel.trig_mode]
    assert [f.text() for f in fields] == [""] * len(fields)
    assert [box.currentText() for box in lists] == [""] * len(lists)
    assert all(box.checkState() == Qt.PartiallyChecked for box in panel.ch_boxes.values())
    panel.show()
    idle(qtbot, panel)
    assert (panel.vdiv_edits[1].text(), panel.coupling_combos[1].currentText(), panel.probe_combos[1].currentText()) \
        == ("5 V", "AC", "10x")
    assert panel.ch_boxes[1].checkState() == Qt.Checked and panel.ch_boxes[3].checkState() == Qt.Unchecked


def test_a_click_on_a_tick_that_was_not_read_switches_the_channel_on(page, qtbot):
    panel, sim, _link = page()
    sim.ch_state[3]["on"] = False
    panel.ch_boxes[3].click()
    idle(qtbot, panel)
    assert sim.ch_state[3]["on"] and panel.ch_boxes[3].checkState() == Qt.Checked


# ---- math channels: kept for the scope and saved with its captures, as with the Hantek DSO2D15

MUL = {"id": "M1", "expr": {"op": "mul", "args": [{"ch": 1}, {"ch": 2}]}}
SUB = {"id": "M1", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}}


@pytest.fixture
def with_math(page, qtbot):
    """`with_math(kind)`: a page whose scope has both inputs on, and what it saved."""
    def make(kind="siglent"):
        panel, sim, _link = page(kind)
        for ch in (1, 2):
            sim.ch_state[ch]["on"] = True
        panel.saved, panel.changed = [], []
        panel.capture_saved.connect(panel.saved.append)
        panel.record_changed.connect(panel.changed.append)
        return panel

    return make


def on_disk(panel, name):
    return next(r for r in panel.library.list_captures() if r.name == name)


@pytest.mark.parametrize("kind", ["siglent", "rigol", "handheld"])
def test_math_is_saved_with_a_capture(with_math, qtbot, kind):
    panel = with_math(kind)
    panel.view.edit_math([MUL])
    panel.request_capture()
    idle(qtbot, panel)
    assert on_disk(panel, panel.saved[0].name).math == [MUL]
    assert panel.last_capture_math == [MUL]

    panel.view.edit_math([SUB])                         # on the capture that is shown: its file follows
    assert on_disk(panel, panel.saved[0].name).math == [SUB]
    assert panel.last_capture_math == [SUB] and [r.math for r in panel.changed] == [[SUB]]


def test_math_is_saved_with_capture_all(with_math, qtbot):
    panel = with_math()
    panel.view.edit_math([MUL])
    panel.request_bench_capture("run", {"id": "g", "started": "2027-01-02T10:00:00", "instruments": ["bench"]})
    idle(qtbot, panel)
    assert on_disk(panel, panel.saved[0].name).math == [MUL]


def test_math_is_saved_with_a_live_frame(with_math, qtbot):
    panel = with_math()
    panel.live_button.setChecked(True)
    qtbot.waitUntil(lambda: panel.last_capture is not None, timeout=5000)
    panel.stop_live()
    idle(qtbot, panel)
    panel.view.edit_math([MUL])
    assert panel.changed == [] and panel.library.list_captures() == []      # a frame has no file
    panel.request_save_current_frame()
    panel.view.edit_math([SUB])                         # while it is being saved
    idle(qtbot, panel)
    assert on_disk(panel, panel.saved[0].name).math == [SUB]


def test_math_edited_during_a_capture_reaches_its_file(with_math, qtbot):
    panel = with_math()
    panel.view.edit_math([MUL])
    panel.request_capture()
    panel.view.edit_math([SUB])
    idle(qtbot, panel)
    assert on_disk(panel, panel.saved[0].name).math == [SUB] == panel.last_capture_math


def test_math_that_cannot_be_written_is_said(with_math, qtbot):
    panel = with_math()
    panel.request_capture()
    idle(qtbot, panel)

    def locked(*_args, **_kwargs):
        raise OSError("the file is locked")

    panel.library.set_math = locked
    panel.view.edit_math([MUL])
    assert len(panel.said) == 1 and "Math not saved" in panel.said[0] and "the file is locked" in panel.said[0]


def test_math_is_kept_for_each_scope(made, qtbot):
    win, _worker, cfg = made
    scope = InstrumentConfig("bench", "siglent-sds800x-hd", address=ADDRESS)
    math = DeviceMath(cfg)
    math.set("bench", [MUL])
    math.set("other", [SUB])
    panel = ScpiScopePanel(scope, win.library, fake=True, device_math=math)
    qtbot.addWidget(panel)
    assert panel.view.math() == [MUL]
    panel.view.edit_math([])
    assert math.get("bench") == [] and math.get("other") == [SUB]
    panel.shutdown()
