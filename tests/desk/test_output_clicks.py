"""A click on the supply or load panel is about what the panel showed when the button went down: ON goes out at exactly
the settings shown or not at all, and a confirmation, "Enable again" or Override is for the OFF, the Safe State or the
program that was shown, not for a newer one."""
from __future__ import annotations

import dataclasses
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, Qt, QThreadPool  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from metrideck.drivers.scpi_profile import LOAD_INPUT  # noqa: E402
from metrideck.outputs.profile import compiled  # noqa: E402
from metrideck.outputs.wire import to_wire  # noqa: E402

from outputs.rig import OFF3, VOLTS, Pause, in_thread  # noqa: E402
from .output_rig import LOAD, SCRIPT_PID, SUPPLY  # noqa: E402

OUT = QPoint(-10, -10)


# ---- ON at the settings shown ------------------------------------------------------------------------
def _on_as_shown(spd, panel) -> None:
    """Click ON; then: either it did not go on, or it went on at what the boxes showed at the click."""
    shown = panel.box("v").value(), panel.box("i").value()
    panel.click("toggle")
    if spd.on():
        v, i = spd.sim.setting("CH1")
        assert (round(v, 3), round(i, 3)) == shown, (shown, (v, i), panel.heard)


def test_switching_on_with_settings_the_panel_does_not_know_reads_them_first(spd, panel):
    """A view that does not say the settings (it has not read them) is no ground for ON."""
    spd.did(on=False)
    panel.read()
    spd.did(volts=30)
    view, public = spd.engine.view(), spd.published()
    public["outputs"] = to_wire(dataclasses.replace(view, outputs=tuple(
        dataclasses.replace(o, v_set=None, i_set=None) if o.channel == "CH1" else o for o in view.outputs)))
    panel.publish(public)
    panel.click("toggle")
    assert not spd.on() and panel.said("settings"), panel.heard
    assert panel.box("v").value() == 30.0               # read: now shown, and the next click decides


def test_switching_on_with_a_value_typed_but_not_applied_is_refused(spd, panel):
    """The box shows what was typed, the output would go on at what it has: that is not what is shown."""
    panel.read()
    panel.box("v").setValue(9.0)
    panel.w._psu_controls["CH1"]["edited"].add("v_spin")
    panel.click("toggle")
    assert not spd.on() and panel.said("Apply"), panel.heard


@pytest.mark.parametrize("box, applied, shown, cmd", [("v", 30, 5, "CH1:VOLTage 30"),
                                                      ("i", 0.006, 0.001, "CH1:CURRent 0.006")])
def test_on_queued_behind_an_apply_of_another_value_is_refused(spd, panel, box, applied, shown, cmd):
    """Also of one so near that it is within the profile's tolerance: that is not what is shown."""
    spd.sim.outputs["CH1"].i_set = 0.001
    panel.read()
    apply = spd.hold(cmd)
    panel.box(box).setValue(applied)
    panel.click("apply", wait=False)
    assert apply.inside.wait(5)
    panel.box(box).setValue(shown)
    panel.click("toggle", wait=False)
    apply.go.set()
    panel.settle()
    assert not spd.on(), (spd.sim.setting("CH1"), panel.heard)


def test_on_after_an_apply_finished_behind_a_publication_is_at_what_is_shown(spd, panel):
    """The completion of an older Apply does not leave a box showing what the output does not have."""
    panel.read()
    panel.box("v").setValue(6)
    panel.click("apply", wait=False)
    assert QThreadPool.globalInstance().waitForDone(5000)
    spd.did(volts=30, on=False)
    panel.publish()
    panel.settle()
    _on_as_shown(spd, panel)


def test_on_with_a_box_left_over_from_before_is_refused_by_the_engine(spd, panel):
    """Whatever the panel's timing, the engine checks the settings shown right before ON."""
    panel.read()
    spd.did(volts=30)
    panel.w._paint_outputs()                            # nothing new painted: the panel still shows 5 V
    assert panel.box("v").value() == 5.0
    panel.click("toggle")
    assert not spd.on()


def test_on_while_another_setting_is_being_verified_is_not_at_an_unseen_value(spd, panel):
    """A setting on its way is not shown as the old one with a decision that works."""
    panel.read()
    script, b, check = spd.script(), spd.engine.open_session("B"), Pause()

    def hold(cmd, _conn):
        spd.sent.append(cmd)
        if cmd.startswith(VOLTS) and spd.sim.setting("CH1")[0] == 30:
            check()
    spd.sim.hook = hold
    t, _ = in_thread(lambda: script.set_voltage("CH1", 30))
    assert check.inside.wait(5)
    other_off = spd.engine.submit_apply(b, None, "CH2", on=False)
    panel.publish()
    check.go.set()
    t.join(5)
    other_off.result(5)
    spd.sim.hook = spd.heard
    _on_as_shown(spd, panel)
    spd.engine.end_session(b, clean=True)


def test_on_held_while_two_applies_finish_goes_on_at_what_was_shown_at_the_press_or_not_at_all(qtbot, spd, panel):
    """An older Apply's completion does not clear a newer edit of the same value, and what ON was pressed on is what
    it shows at the release."""
    panel.read()
    panel.w.show()
    qtbot.wait(20)
    panel.click("toggle", "CH2")                        # the panel keeps control
    v, on = panel.box("v"), panel.button("toggle")
    v.setValue(4)
    first = spd.hold(VOLTS)
    v.setValue(5)
    panel.click("apply", wait=False)
    assert first.inside.wait(5)
    v.setValue(30)
    panel.click("apply", wait=False)
    v.setValue(5)
    qtbot.mousePress(on, Qt.LeftButton)
    first.go.set()
    panel.settle()
    qtbot.mouseRelease(on, Qt.LeftButton)
    panel.settle()
    assert not spd.on(), (spd.sim.setting("CH1"), panel.heard)


@pytest.mark.parametrize("volts", [5.0625, 5.0004, 5.0005])
def test_on_at_a_setting_on_a_half_step_goes_out(spd, panel, volts):
    """The box and the check round alike."""
    spd.sim.outputs["CH1"].v_set = volts
    panel.read()
    panel.click("toggle")
    assert spd.on(), panel.heard


def test_on_is_refused_when_the_current_crossed_a_rounding_boundary_since_the_read(qtbot, spd, panel):
    """Read at 0.0004 A (shown 0.000 A), 0.0006 A by the click (0.001 A): not switched on."""
    spd.sim.outputs["CH1"].i_set = 0.0004
    panel.read()
    spd.sim.outputs["CH1"].i_set = 0.0006
    qtbot.mouseClick(panel.button("toggle"), Qt.LeftButton)
    panel.settle()
    assert not spd.on(), panel.heard


@pytest.mark.parametrize("model", [SUPPLY, LOAD])
def test_an_output_that_cannot_report_its_settings_says_so_and_offers_no_on(make_instrument, make_panel, model):
    """No read can make ON checkable: it says so once, and ON is not offered (OFF still is)."""
    inst = make_instrument(model)
    p, load = make_panel(inst), model == LOAD
    name, cmds = "set_level_cc" if load else "set_voltage", inst.profile.commands.copy()
    cmds[name] = dataclasses.replace(cmds[name], query=None, readback_verify=False)
    inst.engine.profile = compiled(dataclasses.replace(inst.profile, commands=cmds))
    if load:
        _load_is_in_cc(inst)
    p.read()
    assert not p.button("toggle").isEnabled() and p.button("off").isEnabled()
    assert "cannot" in p.button("toggle").toolTip()
    opened = inst.opened
    p.w.request_load_toggle(True) if load else p.w.request_psu_output("CH1", True)
    p.settle()
    assert not inst.on(LOAD_INPUT if load else "CH1") and p.said("cannot report"), p.heard
    assert inst.opened == opened


# ---- ... and the load, in the mode and at the level shown ----------------------------------------------
def _load_is_in_cc(sdl) -> None:
    with sdl.script() as script:
        script.apply_input(mode="CC", level=0.5, on=False)


def test_input_on_after_an_apply_finished_behind_a_publication_is_in_the_mode_shown(sdl, load):
    _load_is_in_cc(sdl)
    load.read()
    load.w._load_mode_combo.setCurrentText("CV")
    load.w._load_level_spin.setValue(1)
    load.w.request_load_apply()
    assert QThreadPool.globalInstance().waitForDone(5000)
    with sdl.script() as script:
        script.apply_input(mode="CR", level=50, on=False)
    load.publish()
    load.settle()
    shown = load.w._load_mode_combo.currentText()
    load.click("toggle")
    assert not sdl.sim.load_on or shown == sdl.sim.load_mode, (shown, sdl.sim.load_mode, load.heard)


def test_input_on_queued_behind_an_apply_of_a_nearby_level_is_refused(sdl, load):
    _load_is_in_cc(sdl)
    load.read()
    apply = sdl.hold("IMMediate 0.5050")
    load.w._load_level_spin.setValue(0.505)
    load.w.request_load_apply()
    assert apply.inside.wait(5)
    load.w._load_level_spin.setValue(0.5)
    load.click("toggle", wait=False)
    apply.go.set()
    load.settle()
    assert not sdl.sim.load_on, (sdl.sim.level("CC"), load.heard)


def test_input_on_is_refused_when_the_level_crossed_a_rounding_boundary_since_the_read(qtbot, sdl, load):
    sdl.sim.levels["CC"] = 0.0004
    load.read()
    sdl.sim.levels["CC"] = 0.0006
    qtbot.mouseClick(load.button("toggle"), Qt.LeftButton)
    load.settle()
    assert not sdl.sim.load_on, load.heard


def test_a_refused_input_on_shows_the_mode_the_load_is_in(sdl, load):
    """Read in CC, in CR by the click: refused, and the unedited boxes show CR and its level."""
    _load_is_in_cc(sdl)
    load.read()
    sdl.sim.load_mode = "CR"
    load.click("toggle")
    assert not sdl.sim.load_on, load.heard
    assert load.w._load_mode_combo.currentText() == "CR" and load.w._load_own == ("CR", sdl.sim.level("CR"))


def test_a_mode_shown_without_its_level_is_still_the_loads(sdl, load):
    """A view with the mode but no level (its level could not be read) shows that mode, not the one before at the old
    level; ON is not offered on it until the level is read."""
    _load_is_in_cc(sdl)
    load.read()
    view = load.w._status
    load.w._take_published(dataclasses.replace(view, seq=view.seq + 1, outputs=tuple(
        dataclasses.replace(o, mode="CR", level=None) if o.channel == LOAD_INPUT else o for o in view.outputs)))
    load.w._paint_outputs()
    assert load.w._load_mode_combo.currentText() == "CR" and load.w._load_own is None


# ---- a click while the panel already knows better, and has not shown it --------------------------------
class Shown:
    """A button that is about something shown (`confirm`: the last OFF of CH3; `rearm`: the last Safe State), and the
    other program that then brings about a `newer` one (which the instrument ignores)."""

    def __init__(self, spd, panel, which: str) -> None:
        self.spd, self.panel, self.which, self.script = spd, panel, which, spd.script()
        self.again()
        panel.read()
        self.button = panel.button(which, "CH3")
        panel.w.show()
        panel.w.activateWindow()

    def again(self) -> None:
        self.script.safe_state() if self.which == "rearm" else self.script.set_output("CH3", False)

    def newer(self, *, published: bool = True) -> None:
        if self.which == "confirm":
            self.script.set_output("CH3", True)
            self.spd.sim.ignore(OFF3, 10)
        self.again()
        if published:
            self.panel.publish()

    def check_untouched(self) -> None:
        self.panel.settle()
        if self.which == "rearm":
            assert self.spd.engine.view().latched, self.panel.heard
        else:
            assert self.spd.output("CH3").needs_off and not self.panel.said("confirmed off by you"), self.panel.heard


@pytest.fixture(params=["confirm", "rearm"])
def shown(request, spd, panel):
    return Shown(spd, panel, request.param)


def test_a_click_is_about_the_off_or_safe_state_shown(shown, monkeypatch):
    shown.newer(published=False)
    seen = shown.panel.held_view(monkeypatch, taken=True)
    shown.button.click()
    seen.go.set()
    shown.check_untouched()


def test_switching_on_is_decided_on_what_was_shown(spd, panel, monkeypatch):
    panel.read()
    spd.did(volts=30, on=False)
    seen = panel.held_view(monkeypatch, taken=True)
    panel.click("toggle", wait=False)
    seen.go.set()
    panel.settle()
    assert not spd.on()


def test_confirm_off_is_about_the_engine_the_panel_showed(spd, panel, make_instrument):
    spd.script().safe_state()
    panel.publish()
    other = make_instrument()                           # the panel's next connection: another engine
    b = other.script()
    b.set_output("CH3", True)
    other.sim.ignore(OFF3, 10)
    b.safe_state()
    assert other.output("CH3").off_generation == spd.output("CH3").off_generation
    panel.w.request_confirm_off("CH3")
    panel.settle()
    assert other.output("CH3").needs_off


# ---- Override is about the program shown ---------------------------------------------------------------
def _another_takes_over(spd, script) -> None:
    script.set_output("CH1", False)
    script.close()
    spd.script("other", 2222).set_output("CH1", True)


@pytest.mark.parametrize("looked", [False, True])
def test_override_is_not_decided_on_a_view_the_panel_only_saw_published(spd, panel, looked):
    """The controller the panel overrides is one its own look saw."""
    if looked:
        panel.read()
    spd.script().set_output("CH1", True)
    panel.publish()
    panel.override()
    assert spd.on() and panel.said("look at it first"), panel.heard
    panel.read()
    panel.override()
    assert not spd.on()


def test_the_controller_shown_is_the_newest_and_override_takes_that_one(spd, panel):
    script = spd.script()
    script.set_output("CH1", True)
    panel.publish()
    _another_takes_over(spd, script)
    panel.read()
    assert "2222" in panel.w._control_label.text(), panel.w._control_label.text()
    panel.override()
    assert not spd.on()


def test_override_is_not_decided_on_a_controller_the_panel_has_not_shown(spd, panel, monkeypatch):
    script = spd.script()
    script.set_output("CH1", True)
    panel.read()
    assert str(SCRIPT_PID) in panel.w._control_label.text()
    _another_takes_over(spd, script)
    seen = panel.held_view(monkeypatch, taken=True)
    panel.w.override()
    seen.go.set()
    panel.settle()
    assert spd.on()


# ---- a press: one input's, from down to up -------------------------------------------------------------
@pytest.mark.parametrize("by", ["mouse", "key"])
def test_a_press_and_its_release_click_the_button(qtbot, spd, panel, by):
    button = Shown(spd, panel, "confirm").button
    assert spd.output("CH3").needs_off
    button.setFocus()
    qtbot.wait(30)
    qtbot.mouseClick(button, Qt.LeftButton) if by == "mouse" else qtbot.keyClick(button, Qt.Key_Space)
    panel.settle()
    assert not spd.output("CH3").needs_off and panel.said("confirmed off by you"), panel.heard


def test_a_press_is_about_what_was_shown_when_the_button_went_down(qtbot, shown):
    qtbot.mousePress(shown.button, Qt.LeftButton)
    shown.newer()
    qtbot.mouseRelease(shown.button, Qt.LeftButton)
    shown.check_untouched()


@pytest.mark.parametrize("meanwhile", ["nothing", "the right button", "a key pressed elsewhere"])
def test_dragged_out_and_back_is_the_same_press(qtbot, shown, meanwhile):
    """... also if another input is let go in between: a Space that was pressed in another box does not end the
    mouse's press."""
    box = shown.panel.box("v")
    box.setFocus()
    qtbot.wait(30)
    if meanwhile == "a key pressed elsewhere":
        qtbot.keyPress(box, Qt.Key_Space)
    qtbot.mousePress(shown.button, Qt.LeftButton)
    qtbot.mouseMove(shown.button, OUT)
    shown.newer()
    if meanwhile == "the right button":
        qtbot.mouseRelease(shown.button, Qt.RightButton)
    elif meanwhile == "a key pressed elsewhere":
        qtbot.keyRelease(QApplication.focusWidget(), Qt.Key_Space)
    qtbot.wait(20)
    qtbot.mouseMove(shown.button, shown.button.rect().center())
    qtbot.mouseRelease(shown.button, Qt.LeftButton)
    shown.check_untouched()


def test_a_key_let_go_that_went_down_elsewhere_does_not_click_a_button_held_by_the_mouse(qtbot, shown):
    """Space pressed in a box, the mouse pressed on the button (which takes the focus), Space let go with the pointer
    still on it: no click, then or when the mouse is let go off the button."""
    shown.newer()
    shown.panel.read()
    box = shown.panel.box("v")
    box.setFocus()
    qtbot.wait(30)
    qtbot.keyPress(box, Qt.Key_Space)
    qtbot.mousePress(shown.button, Qt.LeftButton)
    qtbot.keyRelease(QApplication.focusWidget(), Qt.Key_Space)
    qtbot.wait(20)
    shown.panel.settle()
    qtbot.mouseRelease(shown.button, Qt.LeftButton, pos=QPoint(-4, -4))
    shown.check_untouched()


@pytest.mark.parametrize("how", ["released outside", "focus", "disabled", "hidden"])
def test_a_press_that_ends_without_a_click_leaves_nothing_behind(qtbot, spd, panel, how):
    """Let go off the button, or cancelled by Qt (focus moves, the button is disabled or hidden): it binds no later
    click."""
    shown = Shown(spd, panel, "confirm")
    button = shown.button
    button.setFocus()
    qtbot.wait(30)
    if how == "focus":
        qtbot.keyPress(button, Qt.Key_Space)
        panel.box("v").setFocus()
        qtbot.wait(10)
        qtbot.keyRelease(QApplication.focusWidget(), Qt.Key_Space)
    else:
        qtbot.mousePress(button, Qt.LeftButton)
        if how == "released outside":
            qtbot.mouseMove(button, OUT)
            qtbot.mouseRelease(button, Qt.LeftButton, pos=OUT)
        elif how == "disabled":
            button.setEnabled(False)
        else:
            button.hide()
    qtbot.wait(20)
    assert panel.w._pressed == {}, panel.w._pressed
    shown.again()
    panel.publish()
    panel.w.request_confirm_off("CH3")
    panel.settle()
    assert not spd.output("CH3").needs_off


def test_a_click_inside_a_nested_release_does_not_pass_without_its_press(qtbot, spd, panel):
    """The outer release's click is still a person's after a nested one: refused if its press was cancelled."""
    shown = Shown(spd, panel, "confirm")
    shown.newer()
    panel.read()
    btn = shown.button
    qtbot.mousePress(btn, Qt.LeftButton)

    def nested():
        btn.released.disconnect(nested)
        btn.hide()                                      # the press is cancelled
        btn.show()
        qtbot.keyRelease(btn, Qt.Key_Space)
        shown.again()                                   # a newer OFF, also not proven
        panel.publish()
    btn.released.connect(nested)
    qtbot.mouseRelease(btn, Qt.LeftButton)
    shown.check_untouched()
