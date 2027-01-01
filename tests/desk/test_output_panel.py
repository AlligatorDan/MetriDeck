"""The supply and load panel: what it shows, what it sends, and which view of the outputs it goes by. What a click is
decided on is in `test_output_clicks.py`, closing the window in `test_output_closing.py`."""
from __future__ import annotations

import os
import threading

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QThreadPool  # noqa: E402

from metrideck.desk.scpi_panel import urgent_pool  # noqa: E402
from metrideck.drivers.scpi_profile import LOAD_INPUT  # noqa: E402
from metrideck.errors import ControlEnded, DsoError, ServiceGone, StaleDecision  # noqa: E402
from metrideck.outputs.driver import SupplyDriver  # noqa: E402

from outputs.rig import OFF1, ON1, ON2, STATE, Pause  # noqa: E402
from .output_rig import SCRIPT_PID  # noqa: E402

UNSEEN = "may be ON (it can no longer be looked at)"


# ---- what is shown -----------------------------------------------------------------------------------
def test_a_new_panel_does_not_claim_to_know_the_output(panel):
    assert panel.state() == "UNKNOWN" and panel.left_on == []


def test_the_panel_shows_what_the_engine_knows(spd, panel):
    spd.sim.press("CH1", True)
    panel.read("CH1")
    assert panel.state() == "ON" and panel.left_on == ["CH1 is ON"]
    panel.click("off")
    assert not spd.on() and panel.state() == "OFF"


def test_output_off_is_one_click_while_the_state_is_unknown(spd, panel):
    spd.sim.press("CH1", True)
    panel.click("off")
    assert not spd.on() and panel.state() == "OFF"


def test_switching_on_needs_something_to_decide_on(spd, panel):
    panel.switch(True)
    assert not spd.on() and ON1 not in spd.sent and panel.said("reading it first")
    panel.switch(True)
    assert spd.on()


def test_the_status_stays_as_it_is_while_the_panel_reads_by_itself(spd, panel, monkeypatch):
    """That happens once a second."""
    panel.read()
    panel.publish()
    shown, label = [], panel.w._status_label
    before, sets = label.text(), label.setText
    monkeypatch.setattr(label, "setText", lambda text: (shown.append(text), sets(text)))
    for _ in range(2):
        panel.w._on_poll_tick()
        panel.settle()
    assert before not in ("Working…", "Ready") and set(shown) <= {before}
    panel.w.request_psu_read()
    panel.settle()
    assert "Working…" in shown and label.text() == before


def test_switching_on_is_shown_from_the_click(spd, panel):
    panel.read()
    on = spd.hold(ON1)
    panel.w.request_psu_output("CH1", True)
    assert panel.state() == "SWITCHING ON…"
    assert on.inside.wait(5)
    assert panel.state() == "SWITCHING ON…"
    on.go.set()
    panel.settle()
    assert panel.state() == "ON"


def test_losing_the_connection_shows_unknown_and_the_next_click_connects_again(spd, panel):
    panel.turn_on()
    assert panel.state() == "ON"
    readings = []
    panel.w.readings_updated.connect(readings.append)
    spd.cut = True
    panel.read("CH1")
    assert panel.state().startswith("UNKNOWN (was ON at ")
    assert "5" not in panel.button("readout").text() and readings[-1]["CH1.voltage"][0] is None
    assert panel.left_on == [f"{ch} {UNSEEN}" for ch in ("CH1", "CH2", "CH3")]
    panel.read("CH1")
    assert panel.state() == "ON" and spd.opened == 2, "the next click connects again"


def test_the_channel_that_cannot_report_itself_needs_a_persons_word(spd, panel):
    panel.read()
    panel.click("toggle", "CH3")
    assert spd.on("CH3") and panel.state("CH3") == "UNKNOWN (ON sent)" and panel.left_on == ["CH3 is ON"]
    panel.click("off", "CH3")
    assert panel.state("CH3") == "UNKNOWN (OFF sent: look at it)"
    assert panel.left_on == ["CH3 OFF sent, not confirmed"] and panel.offers("confirm", "CH3")
    panel.click("confirm", "CH3")
    assert panel.state("CH3") == "UNKNOWN (OFF sent)"
    assert panel.left_on == [] and not panel.offers("confirm", "CH3")


def test_an_output_whose_report_contradicted_its_on_is_confirmed_off_by_a_person(spd, panel):
    """It read OFF after ON went out, so its OFF after a Safe State is no proof."""
    panel.read()
    spd.sim.delay(ON1)                                  # it does not go on (yet): it reads OFF
    panel.switch(True)
    panel.click("safe_state")
    assert not spd.on() and "CH1" in panel.w.outputs_to_confirm()
    assert panel.state() == "UNKNOWN (OFF sent: look at it)" and panel.offers("confirm")
    panel.click("confirm")
    assert "CH1" not in panel.w.outputs_to_confirm() and not panel.offers("confirm")


def test_a_program_whose_off_did_not_take_is_not_said_to_have_switched_it_on(spd, panel):
    """The output was left on by a program that has closed; the one that answers for it now only tried to switch
    it off."""
    spd.did(on=True)
    spd.sim.ignore(OFF1, 2)
    with pytest.raises(DsoError):
        spd.script().set_output("CH1", False)
    panel.read()
    tip = panel.w._outputs["CH1"].tip
    assert "Switched on by" not in tip and "python" in tip and "not confirmed" in tip, tip


# ---- Safe State --------------------------------------------------------------------------------------
def test_safe_state_says_which_channel_may_still_be_on(spd, panel):
    panel.turn_on()
    panel.switch(True, "CH2")
    spd.fail(OFF1)
    panel.click("safe_state")
    assert not spd.on("CH2")
    panel.read()                # (the engine tries again by itself, on a new link: the service tells the desktop, then)
    assert (panel.state("CH1"), panel.state("CH2")) == ("ON (OFF not confirmed)", "OFF"), "as the supply says"
    assert any("SAFE STATE FAILED" in m and "CH1" in m and "CH2:" not in m for m in panel.heard)
    assert "CH1 is ON" in panel.left_on


def test_an_off_that_is_not_confirmed_is_said_until_it_is(spd, panel):
    """However often the output is read meanwhile, and also if it reads OFF without its OFF having got there."""
    panel.turn_on()
    spd.fail(OFF1, count=1000)
    panel.click("safe_state")
    for _ in range(2):
        panel.read()
        assert panel.state() == "ON (OFF not confirmed)" and panel.button("readout").text().startswith("5")
        assert "it may still be on" in panel.w._outputs["CH1"].tip
    spd.sim.press("CH1", False)
    panel.read()
    assert spd.output().needs_off and panel.state() == "OFF, not confirmed: may be ON"
    spd.sim._faults.clear()
    panel.click("off")
    assert not spd.output().needs_off and panel.state() == "OFF"
    assert "not confirmed" not in panel.w._outputs["CH1"].tip


def test_an_off_of_a_load_that_is_not_confirmed_is_said_until_it_is(sdl, load):
    load.read()
    load.click("toggle")
    off = sdl.engine.profile.switch_command(LOAD_INPUT, False)
    sdl.sim.ignore(off, 1000)
    load.click("safe_state")
    load.read()
    assert load.state() == "ON (OFF not confirmed)" and "it may still be on" in load.w._outputs[LOAD_INPUT].tip
    sdl.sim._faults.clear()
    load.click("off")
    assert load.state() == "OFF" and "not confirmed" not in load.w._outputs[LOAD_INPUT].tip


def test_after_a_safe_state_nothing_goes_on_until_it_is_enabled_again(spd, panel):
    panel.turn_on()
    panel.click("safe_state")
    assert not spd.on() and panel.said("confirmed OFF", "CH3", "Enable outputs again")
    assert panel.offers("rearm") and not panel.button("toggle").isEnabled()
    panel.switch(True)                                  # refused by the engine, whatever the button says
    assert not spd.on()
    panel.click("rearm")
    assert not panel.offers("rearm")
    panel.switch(True)                                  # CH3 cannot say it is off: a person must, first
    assert not spd.on() and panel.said("CH3", "Confirm OFF")
    panel.w.request_confirm_off("CH3")
    panel.settle()
    panel.switch(True)
    assert spd.on()


def test_a_safe_state_by_another_program_is_shown(spd, panel):
    panel.turn_on()
    spd.script().safe_state()
    panel.read()
    assert panel.state() == "OFF" and panel.offers("rearm") and "python" in panel.w._latch_label.text()


def test_a_safe_state_while_the_panel_is_busy_does_not_wait_for_it(spd, panel, monkeypatch):
    """... nor behind other panels' work in the shared pool: it has threads of its own."""
    started, pool = [], urgent_pool()
    real = pool.start
    monkeypatch.setattr(pool, "start", lambda task: (started.append(task), real(task))[1])
    panel.turn_on()
    busy = spd.hold("MEASure:VOLTage? CH1")
    panel.w.request_psu_read("CH1")
    assert busy.inside.wait(5)
    panel.w.request_psu_output("CH2", True)             # queued behind the read
    panel.click("safe_state", wait=False)
    assert panel.w.switching_off() and started
    busy.go.set()
    panel.settle()
    assert not spd.on("CH1") and not spd.on("CH2") and ON2 not in spd.sent


def test_a_safe_state_without_a_connection_goes_on_the_urgent_threads(spd, panel, monkeypatch):
    used, real = [], panel.w._start_task
    monkeypatch.setattr(panel.w, "_start_task", lambda *a, pool=None: (used.append(pool), real(*a, pool=pool))[1])
    spd.sim.press("CH1", True)
    panel.safe_state()
    assert not spd.on() and used and used[0] is urgent_pool()


@pytest.mark.parametrize("off_works", [True, False])
@pytest.mark.parametrize("connected", [True, False])
def test_a_safe_state_that_could_not_be_put_on_record_says_so(spd, panel, connected, off_works):
    """... also when it failed: both are said."""
    if connected:
        panel.read()
    spd.script().set_output("CH1", True)
    if not off_works:
        spd.sim.ignore(OFF1, count=10)
    spd.disk_full()
    panel.safe_state()
    said = [m for m in panel.heard if "safe state" in m.lower() and "disk full" in m]
    assert said and (off_works or any("FAILED" in m for m in said)), panel.heard


# ---- Apply sends what a person has chosen --------------------------------------------------------------
def test_the_boxes_show_the_supplys_own_settings_until_somebody_changes_them(spd, panel):
    spd.sim.outputs["CH1"].v_set, spd.sim.outputs["CH1"].i_set = 3.3, 0.25
    panel.read("CH1")
    assert (panel.box("v").value(), panel.box("i").value()) == (3.3, 0.25)
    panel.box("v").setValue(4.0)
    panel.read("CH1")
    assert panel.box("v").value() == 4.0


def test_apply_with_nothing_changed_sends_nothing(spd, panel):
    panel.read()
    panel.click("apply")
    assert spd.settings_sent() == [] and panel.said("nothing to apply")


def test_apply_sends_only_the_box_that_was_changed(spd, panel):
    spd.sim.outputs["CH1"].v_set, spd.sim.outputs["CH1"].i_set = 1.2, 0.04
    panel.box("i").setValue(0.03)
    panel.click("apply")                                # nothing read yet: it reads first
    assert spd.settings_sent() == []
    panel.click("apply")
    assert spd.settings_sent() == ["CH1:CURRent 0.0300"], "the voltage is not this person's to send"
    assert spd.sim.setting("CH1") == (1.2, 0.03)


def test_apply_does_not_undo_a_setting_changed_elsewhere_since(spd, panel):
    panel.read("CH1")
    spd.sim.outputs["CH1"].v_set = 1.8
    panel.box("i").setValue(0.1)
    panel.click("apply")
    assert spd.sim.setting("CH1") == (1.8, 0.1) and panel.box("v").value() == 1.8


def test_a_value_typed_again_is_chosen_too(spd, panel, monkeypatch):
    panel.read()
    asked, real = [], SupplyDriver.apply_output
    monkeypatch.setattr(SupplyDriver, "apply_output", lambda self, ch, **kw: (asked.append((ch, kw)),
                                                                            real(self, ch, **kw))[1])
    for box in (panel.box("v"), panel.box("i")):
        box.lineEdit().textEdited.emit(box.text())
    panel.click("apply")
    assert [(ch, kw["volts"], kw["amps"]) for ch, kw in asked] == [("CH1", 5.0, 1.0)]
    assert spd.settings_sent() == [], "the supply has these values already: nothing is written again"


def test_apply_on_a_live_output_lowers_before_it_raises(spd, panel):
    spd.sim.outputs["CH1"].v_set, spd.sim.outputs["CH1"].i_set = 3.3, 3.0
    panel.turn_on()
    panel.box("v").setValue(12.0)
    panel.box("i").setValue(0.1)
    panel.click("apply")
    assert spd.settings_sent() == ["CH1:CURRent 0.1000", "CH1:VOLTage 12.0000"]


def test_clicks_queued_behind_the_panels_own_off_still_count(spd, panel):
    panel.turn_on()
    off = spd.hold(OFF1)
    panel.w.request_psu_output("CH1", False)
    assert off.inside.wait(5)
    panel.w.request_psu_output("CH2", True)             # decided before the panel's own OFF moved the epoch
    off.go.set()
    panel.settle()
    assert (spd.on("CH1"), spd.on("CH2")) == (False, True)


# ---- the load ------------------------------------------------------------------------------------------
def _load_is_in(sdl, mode: str, *, on: bool | None = None, level: float | None = None) -> None:
    with sdl.script() as script:
        script.apply_input(mode=mode, level=level or {"CC": 0.5, "CR": 100.0}[mode], on=on)


def _apply_load(load, *, mode: str | None = None, level: float | None = None) -> None:
    if mode is not None:
        load.w._load_mode_combo.setCurrentText(mode)
    if level is not None:
        load.w._load_level_spin.setValue(level)
    load.w.request_load_apply()
    load.settle()


def _boxes(load) -> tuple[str, float]:
    return load.w._load_mode_combo.currentText(), load.w._load_level_spin.value()


def test_the_load_panel_shows_what_the_load_said(sdl, load):
    _load_is_in(sdl, "CR", on=True)
    assert load.state() == "UNKNOWN"
    load.read()
    assert load.state() == "ON" and _boxes(load) == ("CR", 100.0) and load.left_on == ["the input is ON"]
    load.click("off")
    assert not sdl.on(LOAD_INPUT) and load.state() == "OFF"


def test_a_new_load_mode_needs_a_level_of_its_own(sdl, load):
    load.read()
    level, sent = _boxes(load)[1], len(sdl.sent)
    _apply_load(load, mode="CR")                        # 2 A is not 2 ohm
    assert len(sdl.sent) == sent and load.said("CR", "level")
    load.w._load_mode_combo.setCurrentText("CC")
    assert _boxes(load)[1] == level, "back to what the load has"
    _apply_load(load, mode="CR", level=50)
    assert sdl.sim.load_mode == "CR" and sdl.sim.level("CR") == 50


def test_a_load_level_alone_is_not_sent_for_a_mode_nobody_has_read(sdl, load):
    _load_is_in(sdl, "CR", on=True)
    _apply_load(load, level=2.0)                        # meant as 2 A: the box starts with CC
    assert sdl.sim.load_mode == "CR" and sdl.sim.level("CR") == 100.0 and _boxes(load) == ("CR", 100.0)


def test_a_load_level_alone_is_meant_for_the_mode_it_was_read_in(sdl, load):
    load.read()                                         # CC
    _load_is_in(sdl, "CR", on=False)                    # changed elsewhere since
    _apply_load(load, level=2.0)                        # meant as 2 A
    assert sdl.sim.load_mode == "CR" and sdl.sim.level("CR") == 100.0, "not 2 ohm"


def test_a_load_mode_set_elsewhere_is_what_the_panel_shows(sdl, load):
    load.read()
    _load_is_in(sdl, "CR", level=50)
    load.publish()
    assert _boxes(load)[0] == "CR"


# ---- what may be on ----------------------------------------------------------------------------------
def test_an_output_off_that_failed_means_it_may_be_on(spd, panel):
    panel.turn_on()
    spd.fail(OFF1)
    panel.switch(False)
    assert panel.left_on == ["CH1 may be ON"]


@pytest.mark.parametrize("click", ["off", "safe state"])
def test_switching_off_without_a_connection_means_it_may_be_on(spd, panel, click):
    spd.cannot_open = DsoError("cannot open")
    panel.switch(False) if click == "off" else panel.safe_state()
    assert panel.left_on == [f"{ch} may be ON" for ch in (("CH1",) if click == "off" else ("CH1", "CH2", "CH3"))]


def test_a_look_that_cannot_reach_the_service_leaves_the_outputs_may_be_on(spd, panel, monkeypatch):
    """An assessment that could not look does not leave the last view standing as if it were current."""
    panel.turn_on()
    with panel.w._driver_lock:
        panel.w._close_driver_locked()
    spd.cannot_open = ServiceGone("lost connection to the scope service")
    monkeypatch.setattr(panel.w, "_can_look_without_starting", lambda: True)
    panel.assess()
    assert f"CH1 {UNSEEN}" in panel.left_on


def test_an_output_that_could_not_be_looked_at_when_closing_is_asked_about(spd, panel):
    """A look that failed on the instrument's side is no all-clear."""
    panel.read()
    assert panel.left_on == []
    spd.sim.press("CH1", True)
    spd.fail(STATE)
    panel.assess()
    assert any(item.startswith("CH1 may be ON") for item in panel.left_on)


def test_after_a_failed_look_before_closing_no_output_is_shown_off(spd, panel, monkeypatch):
    """What was seen before may have changed: it is shown as unknown until it is looked at again."""
    panel.read()
    spd.script().set_output("CH1", True)                # after the panel's last look

    def gone(**_kw):
        raise ServiceGone("no answer")
    monkeypatch.setattr(panel.w._driver, "status", gone)
    monkeypatch.setattr(panel.w._driver, "view", gone)
    assert panel.state() == "OFF"
    panel.assess()
    assert panel.state().startswith("UNKNOWN") and panel.may_be_on(), panel.left_on


# ---- closing the panel ---------------------------------------------------------------------------------
def test_a_clicked_output_off_still_runs_when_the_panel_is_closed(qtbot, spd, panel):
    panel.turn_on()
    busy = spd.hold("MEASure:VOLTage? CH2")
    panel.w.request_psu_read("CH2")
    assert busy.inside.wait(5)
    panel.click("off", wait=False)
    panel.click("toggle", "CH2", wait=False)
    assert panel.w.shutdown() is False
    busy.go.set()
    qtbot.waitUntil(panel.w.shutdown, timeout=5000)
    assert not spd.on("CH1")
    assert not spd.on("CH2"), "the queued ON is dropped"


def test_closing_while_a_safe_state_waits_to_go_out_keeps_the_connection_for_it(qtbot, spd, panel, monkeypatch):
    """A read that ends after the panel closed must not close the connection the Safe State still needs."""
    panel.turn_on()
    drv, closed, read, safe = panel.w._driver, [], Pause(), Pause()

    def first(before, real):
        return lambda *a, **kw: (before(), real(*a, **kw))[1]
    monkeypatch.setattr(drv, "close", first(lambda: closed.append(threading.current_thread().name), drv.close))
    monkeypatch.setattr(drv, "urgent_off", first(safe, drv.urgent_off))
    monkeypatch.setattr(drv, "status", first(read, drv.status))
    panel.w.request_psu_read("CH1")
    assert read.inside.wait(2)
    panel.w.request_safe_state()
    assert safe.inside.wait(2)
    panel.w.shutdown()
    read.go.set()
    qtbot.wait(300)
    assert not closed, "the connection was closed while the Safe State still needed it"
    safe.go.set()
    qtbot.waitUntil(lambda: bool(closed), timeout=5000)
    assert not spd.on() and spd.engine.view().latched and "MainThread" not in closed


# ---- other programs ----------------------------------------------------------------------------------
def test_the_panel_lets_other_programs_in_after_each_change(spd, panel):
    panel.read()
    panel.box("v").setValue(3.0)
    panel.click("apply")
    assert spd.engine.view().controller is None
    spd.script().set_output("CH2", True)                # nothing of the panel's is on: another program may
    assert spd.on("CH2")


def test_the_panel_keeps_control_while_it_has_an_output_on(spd, panel):
    panel.turn_on()
    assert spd.engine.view().controller_name == "MetriDeck"
    with pytest.raises(Exception, match="controlled by MetriDeck"):
        spd.script().set_output("CH2", True)


def test_after_somebody_else_switched_off_a_click_on_the_old_view_is_refused(spd, panel):
    panel.turn_on()
    spd.script().set_output("CH1", False)               # anybody may switch off
    panel.switch(True, "CH2")                           # clicked on a view from before that
    assert not spd.on("CH2") and panel.said("python switched CH1 off", "click again")
    assert panel.state() == "OFF", "the panel shows what is true now"
    panel.switch(True, "CH2")                           # a new click on what is shown now
    assert spd.on("CH2")


def test_an_off_by_another_program_inside_the_panels_own_letting_go_still_makes_its_view_stale(spd, panel):
    """Only the epoch change the panel's own operation made carries its decision over."""
    panel.turn_on("CH1")
    panel.turn_on("CH2")
    decided = panel.w._decided()                        # the person looks: CH1 and CH2 ON
    drv, script = panel.w._driver, spd.script()
    own = drv.release_control

    def letting_go():                                   # another program's OFF lands while the panel lets go
        script.set_output("CH1", False)
        return own()                                    # refused: CH2 is still on, so it moves nothing itself
    drv.release_control = letting_go
    panel.w._let_others_in(drv)
    with pytest.raises((StaleDecision, ControlEnded)):
        drv.apply_output("CH1", on=True, **panel.w._as_decided(drv, decided))
    assert not spd.on("CH1"), "a click on the view from before the other program's OFF is not carried out"


# ---- what the service publishes ----------------------------------------------------------------------
def test_what_another_program_did_is_shown_from_what_the_service_publishes(spd, panel):
    """The panel does not keep showing the old state or settings until its own next look."""
    panel.read()
    assert panel.state() == "OFF"
    old = spd.published()
    spd.script().apply_output("CH1", volts=30, on=True)
    panel.publish()
    assert panel.state() == "ON" and panel.box("v").value() == 30.0
    panel.publish(old)
    assert panel.state() == "ON" and panel.box("v").value() == 30.0, "an older view does not replace a newer one"


def test_an_on_published_before_the_first_look_is_asked_about_when_closing(spd, panel):
    spd.script().set_output("CH1", True)
    panel.publish()
    assert panel.state() == "ON" and panel.left_on == [f"CH1 is ON (python, PID {SCRIPT_PID})"]
    spd.cannot_open = ServiceGone("cut")
    panel.assess()
    assert panel.left_on and not panel.w.assessing()


@pytest.mark.parametrize("looked", [False, True])
def test_an_own_look_that_ends_late_does_not_replace_a_newer_publication(spd, panel, monkeypatch, looked):
    if looked:
        panel.read()
    late = panel.held_view(monkeypatch, taken=False)
    spd.script().apply_output("CH1", volts=30, on=True)
    panel.publish()
    assert panel.state() == "ON" and panel.box("v").value() == 30.0
    late.go.set()
    panel.settle()
    assert panel.state() == "ON" and panel.box("v").value() == 30.0 and panel.may_be_on(), panel.left_on


def test_a_read_delivered_late_does_not_put_old_measurements_next_to_a_newer_state(spd, panel):
    """What it measures is painted from the view painted with its state."""
    panel.read()
    panel.w.request_psu_read("CH1")
    assert QThreadPool.globalInstance().waitForDone(5000)   # read while OFF; its answer not delivered yet
    script = spd.script()
    script.set_voltage("CH1", 30)
    script.set_output("CH1", True)
    script.read_output("CH1")
    panel.publish()
    panel.settle()
    assert panel.state() == "ON" and panel.button("readout").text().startswith("30"), panel.button("readout").text()
    summary = panel.w.bench_summary()
    assert "0 V" not in summary.split("ON", 1)[-1].split()[0:2], summary


def test_measurements_are_not_shown_for_a_state_they_were_not_taken_in(spd):
    script = spd.script()
    script.set_voltage("CH1", 30)
    script.read_output("CH1")                           # measured while OFF
    script.set_output("CH1", True)                      # no measurement since
    assert spd.output().state == "on" and spd.output().v_meas is None


@pytest.mark.parametrize("how", ["link lost", "cannot open", "safe state", "assess"])
def test_what_is_shown_goes_stale_in_the_order_of_the_views(spd, panel, monkeypatch, how):
    """Marking what is shown stale replaces it, like showing a view does: both under the one lock, or a view that
    arrives in between is lost."""
    panel.read()
    held, real = [], panel.w._mark_stale_locked
    monkeypatch.setattr(panel.w, "_mark_stale_locked", lambda: (held.append(panel.w._adopt_lock.locked()), real())[1])
    if how == "link lost":
        spd.cut = True
    elif how == "assess":
        spd.sim.reply(STATE, "ERR -113", count=9)
    else:
        with panel.w._driver_lock:
            panel.w._close_driver_locked()
        spd.cannot_open = RuntimeError("service unavailable")
    {"assess": panel.assess, "safe state": panel.safe_state}.get(how, lambda: panel.read("CH1"))()
    assert held and all(held), held


# ---- which engine it is looking at: the rules are in `test_engine_tracker.py`, this is the panel by them -------
def test_two_engines_published_before_the_first_look_make_it_look(spd, panel, make_instrument):
    """... and then an old one's view changes nothing, and is no reason to look again."""
    old = spd.published()
    now = make_instrument()
    now.script().set_output("CH1", True)
    panel.publish(now.published())
    panel.publish(old)
    assert panel.may_be_on(), (panel.state(), panel.left_on)
    panel.settle()
    assert now.opened and panel.state() == "ON", (panel.state(), now.opened)
    panel.publish(old)
    panel.settle()
    heard = len(now.sent)
    for _ in range(3):
        panel.publish(old)
        panel.settle()
    assert len(now.sent) == heard, now.sent[heard:]
    assert panel.state() == "ON" and panel.may_be_on(), panel.left_on


def test_a_new_engine_is_looked_at_until_a_look_succeeds_whatever_the_old_one_publishes(spd, panel, make_instrument):
    """The panel looked at the first engine; another publishes CH1 ON. While its look is held, and after that look
    failed, late views of the first do not make the outputs OFF again."""
    panel.read()
    old, look = spd.published(), spd.hold(STATE)
    new = make_instrument()
    new.script().set_output("CH1", True)
    panel.publish(new.published())
    assert look.inside.wait(5)
    spd.cut = True                                      # the old connection: dead, and not yet known to be
    assert panel.may_be_on()
    panel.publish(old)
    assert panel.may_be_on(), (panel.state(), panel.left_on)
    look.go.set()
    panel.settle()
    panel.publish(old)
    assert panel.may_be_on(), (panel.state(), panel.left_on)
    for _ in range(2):
        panel.publish(new.published())
        panel.settle()
    assert new.opened and panel.state() == "ON", (panel.state(), new.opened, panel.heard)


def test_an_engine_that_published_after_a_look_saw_another_is_looked_at(spd, panel, make_instrument):
    """A and B publish; the panel's look sees B; before its end is handled, C replaces B and publishes CH1 ON. The
    panel looks at C (it connects to it) and shows ON, instead of taking C as settled."""
    a, b = spd.published(), make_instrument()
    panel.publish(a)
    panel.publish(b.published())
    assert QThreadPool.globalInstance().waitForDone(5000)   # the look at B is done; its end not yet handled
    b.cut = True
    c = make_instrument()
    c.script().set_output("CH1", True)
    for _ in range(4):
        panel.publish(c.published())
        panel.settle()
    assert c.opened, "the panel never looked at C"
    assert panel.state() == "ON", panel.state()


@pytest.mark.parametrize("how", ["publications", "safe state", "off"])
def test_a_conflict_the_panel_cannot_connect_for_is_tried_once_until_there_is_news(qtbot, spd, panel, make_instrument,
                                                                                   how):
    """Not even a connection: that is a failed look too. It is not tried over and over, what is shown stays
    unknown, and the next view published looks again."""
    old, now = spd.published(), make_instrument()
    now.script().set_output("CH1", True)
    now.cannot_open = RuntimeError("service unavailable")
    panel.publish(old)
    if how == "publications":
        panel.publish(now.published())
    else:
        panel.w._tracker.published(now.engine.incarnation, 0)   # the conflict, and a click before the panel looks
        panel.w.request_safe_state() if how == "safe state" else panel.w.request_psu_output("CH1", False)
    qtbot.waitUntil(lambda: bool(now.opened), timeout=2000)
    qtbot.wait(300)
    assert now.opened == 1 and not panel.w._busy, (now.opened, panel.heard)
    assert not panel.w._tracker.looking and panel.state() == "UNKNOWN", panel.state()
    now.cannot_open = None
    panel.publish(now.published())
    panel.settle()
    assert now.opened == 2 and panel.state() == "ON", (now.opened, panel.state(), panel.heard)
