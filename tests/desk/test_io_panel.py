"""One board in the I/O tab: what its panel shows, and what it asks for. No service: `io_panel.asked` is what was asked for."""
from __future__ import annotations

import dataclasses
import itertools
import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QGroupBox, QLabel, QPlainTextEdit, QPushButton  # noqa: E402

from metrideck.auxio.profile import load_io_profile  # noqa: E402
from metrideck.auxio.types import ErrorEntry, IoView, Lock, OutputView, Reading, Watched  # noqa: E402
from metrideck.desk import colours  # noqa: E402
from metrideck.desk.io_panel import IoPanel  # noqa: E402
from metrideck.desk.io_terminal import WARNING  # noqa: E402
from metrideck.desk.io_worker import Done  # noqa: E402
from metrideck.drivers.protocols import SafeStateResult  # noqa: E402
from metrideck.instruments.registry import InstrumentConfig  # noqa: E402

from auxio.rig import TEXT, described, profile  # noqa: E402
from service.conftest import OTHER_PID  # noqa: E402

from .looks import buttons, cut, fonts, press, says, seen  # noqa: E402,F401

SAFE = {"dut_power": "off", "fan": 100.0}
CONFIG = InstrumentConfig("fixture", "bench-fixture", "COM7")
AT = time.mktime((2026, 11, 18, 12, 4, 31, 0, 0, -1))
MODES = {name: number for number, name in enumerate(("standby", "cool", "heat", "purge", "vent"))}


class Asked:
    """What the panel asks its worker for, in place of the worker; and the board that a change would reach."""

    def __init__(self) -> None:
        self.asked: list[tuple] = []
        self.what: list[str] = []
        self._numbers = itertools.count(1)

    def _asks(self, what: str) -> int:
        self.what.append(what)
        return next(self._numbers)

    def ask(self, what, fn) -> int:
        fn(self)
        return self._asks(what)

    def make_safe(self, *, lock: bool) -> int:
        self.asked.append(("all safe", lock))
        return self._asks("All safe")

    def let_go(self) -> int:
        self.asked.append(("let go",))
        return self._asks("Disconnect")

    def connect_again(self) -> None:
        self.asked.append(("connect",))

    def set(self, output, value) -> None:
        self.asked.append((output, value))

    def run(self, action, **params) -> None:
        self.asked.append((action, params))

    def rearm(self, revision) -> None:
        self.asked.append(("rearm", revision))

    def use_new_file(self) -> int:
        return self._asks("the new file")

    def errors(self) -> None:
        self.asked.append(("errors",))


def view(of=None, **values) -> IoView:
    """A board that says so. What belongs to the view itself (`contact`, `lock`, ...) is taken as such."""
    of = of or profile()
    parts = {f.name: values.pop(f.name) for f in dataclasses.fields(IoView) if f.name in values}
    outputs = []
    for name, out in of.outputs.items():
        value = values.pop(name, out.safe)
        state = "unknown" if value is None else "safe" if value == out.safe else "away"
        outputs.append(OutputView(name, state, value, value, out.safe, out.unit))
    inputs = []
    for name, channel in of.inputs.items():
        value = values.pop(name, None)
        inputs.append(value if isinstance(value, Reading) else Reading(name, value, channel.unit))
    assert not values, values
    lock = parts.get("lock")
    return dataclasses.replace(
        IoView(instrument="fixture", model=of.id, incarnation="x", seq=1, latched=lock is not None, stop_revision=7,
               controller=None, controller_name=None, controller_pid=0, contact="open", lost_since=None,
               goes_safe_by_itself=of.goes_safe_by_itself, timeout_s=of.settings.timeout_s, outputs=tuple(outputs),
               inputs=tuple(inputs), actions=tuple(of.actions), last_error=None, error_count=0, note=""), **parts)


@pytest.fixture
def make_panel(qtbot):
    def make(**changes) -> IoPanel:
        worker = Asked()
        panel = IoPanel(CONFIG, worker)
        qtbot.addWidget(panel)
        panel.set_profile(profile(**changes))
        panel.asked = worker.asked
        panel.set_looking(True)
        panel.resize(1100, 600)
        panel.show()
        panel.show_view(view(panel.profile))
        return panel
    return make


@pytest.fixture
def io_panel(make_panel):
    return make_panel()


def answers(panel: IoPanel, result=None, error: str = "", held: bool = False) -> None:
    """What was asked for last is done."""
    panel.show_done(Done(len(panel.worker.what), panel.worker.what[-1], result, error, held))


def test_a_safe_value_that_is_not_confirmed_does_not_look_like_one_that_is(io_panel):
    """Read once, or while the board answers for it that it was switched on: nobody may rely on that."""
    now, row = view(io_panel.profile), io_panel.outputs["dut_power"]
    for state, words in (("safe", ""), ("unknown", "not confirmed"), ("away", "not confirmed"), ("safe", "")):
        outputs = tuple(dataclasses.replace(out, state=state) if out.channel == "dut_power" else out for out in now.outputs)
        io_panel.show_view(dataclasses.replace(now, outputs=outputs))
        assert row.sides["off"].isChecked() == (state == "safe")
        assert row.reading.text() == "off" and row.away.text() == words and row.away.isVisible() is bool(words)
        assert io_panel.outputs["fan"].away.text() == ""


def test_escape_cancels_a_number_without_sending(qtbot, io_panel):
    field = io_panel.outputs["fan"].entry.box
    field.setText("40")
    qtbot.keyClick(field, Qt.Key_Escape)
    assert not field.text() and not io_panel.worker.what


def marked(row) -> list[str]:
    return [b.text() for b in seen(row, QPushButton) if b.isChecked()]


def boxes(panel: IoPanel) -> list[str]:
    return [box.title() for box in seen(panel.scroll, QGroupBox)]


def with_modes(*names: str) -> dict:
    """A third output, with values that have names (all of `MODES`, or these)."""
    mode = {"send": "MODE {value}", "reply": "OK", "values": {name: MODES[name] for name in names or MODES}, "safe": "standby"}
    return {"outputs": {**described()["outputs"], "mode": mode}, "reads": [*described()["reads"], {"send": "MODE?",
                                                                                               "reply": "MODE={mode}"}]}


# ---- outputs: what is set ------------------------------------------------------------------------------------------
def test_what_you_type_stays_while_the_readouts_refresh(io_panel, qtbot):
    row = io_panel.outputs["fan"]
    row.field.setFocus()
    qtbot.keyClicks(row.field, "45")
    for value in (100.0, 99.0, 100.0):
        io_panel.show_view(view(fan=value))
    assert row.field.text() == "45" and row.reading.text() == "100 %" and io_panel.asked == []
    qtbot.keyClick(row.field, Qt.Key_Return)
    assert io_panel.asked == [("fan", 45.0)]


def test_nor_does_it_go_when_the_board_is_connected_anew(io_panel, qtbot):
    qtbot.keyClicks(io_panel.outputs["fan"].field, "45")
    io_panel.set_profile(profile())
    assert io_panel.outputs["fan"].field.text() == "45"


def test_a_button_for_each_value_says_what_it_sets(io_panel):
    row = io_panel.outputs["dut_power"]
    assert buttons(row) == ["off", "on"]
    io_panel.show_view(view(dut_power="on"))
    press(row, "on")
    press(row, "off")
    assert io_panel.asked == [("dut_power", "on"), ("dut_power", "off")] and io_panel.worker.what == ["dut_power"] * 2


def test_a_click_marks_nothing_until_the_board_says_so(io_panel):
    row = io_panel.outputs["dut_power"]
    press(row, "on")
    io_panel.show_view(view())
    assert marked(row) == ["off"] and "setting on…" in says(row)
    io_panel.show_view(view(dut_power="on"))
    assert marked(row) == ["on"]


def test_the_buttons_of_one_output_stand_side_by_side(io_panel):
    QApplication.processEvents()
    off, on = (next(b for b in seen(io_panel.outputs["dut_power"], QPushButton) if b.text() == t) for t in ("off", "on"))
    assert off.geometry().top() == on.geometry().top() and 0 <= on.geometry().left() - off.geometry().right() <= 1


def test_from_five_values_on_there_is_a_list_and_choosing_sets_nothing(make_panel):
    panel = make_panel(**with_modes())
    row = panel.outputs["mode"]
    assert buttons(row) == ["Set"] and [row.field.itemText(n) for n in range(row.field.count())] == list(MODES)
    press(row, "Set")
    assert panel.asked == [] and "choose a value for mode first" in says(row)
    row.field.setCurrentText("heat")
    panel.show_view(view(panel.profile, mode="cool"))
    assert panel.asked == [] and row.field.currentText() == "heat" and row.reading.text() == "cool"
    press(row, "Set")
    assert panel.asked == [("mode", "heat")]


def test_four_values_are_buttons(make_panel):
    panel = make_panel(**with_modes("standby", "cool", "heat", "purge"))
    assert buttons(panel.outputs["mode"]) == ["standby", "cool", "heat", "purge"]


@pytest.mark.parametrize("typed", ["101", "-1", "fast", "", "nan"])
def test_a_number_that_is_not_possible_is_not_sent(io_panel, typed):
    row = io_panel.outputs["fan"]
    row.field.setText(typed)
    press(row, "Set")
    assert io_panel.asked == [] and "fan must be 0 to 100 %" in says(row)
    row.field.setText("40")
    press(row, "Set")
    assert io_panel.asked == [("fan", 40.0)] and "must be" not in says(row)


# ---- outputs: what is shown ----------------------------------------------------------------------------------------
def test_the_value_that_the_board_reports_is_large_and_marked(io_panel):
    row = io_panel.outputs["dut_power"]
    assert row.reading.text() == "off" and marked(row) == ["off"]
    press(row, "on")
    assert row.reading.text() == "off" and marked(row) == ["off"] and "setting on…" in says(row)
    io_panel.show_view(view(dut_power="on"))
    assert row.reading.text() == "on" and marked(row) == ["on"]
    answers(io_panel, "on")
    assert "setting" not in says(row)


def test_what_nobody_can_say_is_unknown(io_panel):
    row = io_panel.outputs["dut_power"]
    io_panel.show_view(view(dut_power=None, fan=None))
    assert row.reading.text() == "UNKNOWN" == io_panel.outputs["fan"].reading.text() and marked(row) == []


def test_before_the_board_has_said_anything_everything_is_unknown(qtbot):
    panel = IoPanel(CONFIG, Asked())
    qtbot.addWidget(panel)
    panel.set_profile(profile())
    assert panel.outputs["dut_power"].reading.text() == "UNKNOWN" and panel.inputs["t_board"].reading.text() == "–"


def test_an_output_that_cannot_report_itself_says_so(io_panel):
    row, safe = io_panel.outputs["dut_power"], view()
    told = dataclasses.replace(safe.outputs[0], state="sent", value=None, asked="on")
    io_panel.show_view(dataclasses.replace(safe, outputs=(told, safe.outputs[1])))
    assert row.reading.text() == "told on, cannot report itself" and marked(row) == [] and "safe: off" in says(row)
    told = dataclasses.replace(told, asked="off")
    io_panel.show_view(dataclasses.replace(safe, outputs=(told, safe.outputs[1])))
    assert row.reading.text() == "told off, cannot report itself" and "safe:" not in says(row)


def test_what_is_not_at_its_safe_value_is_marked(io_panel):
    power, fan = io_panel.outputs["dut_power"], io_panel.outputs["fan"]
    assert "safe:" not in says(power) + says(fan)
    io_panel.show_view(view(dut_power="on", fan=40.0))
    assert "safe: off" in says(power) and "safe: 100 %" in says(fan)
    io_panel.show_view(view(dut_power=None))
    assert "safe: off" in says(power) and "safe:" not in says(fan)


def test_what_reads_as_its_safe_value_is_not_marked_before_it_is_certain(io_panel):
    """A board that was just connected is asked twice before its outputs count as safe."""
    row, safe = io_panel.outputs["dut_power"], view()
    io_panel.show_view(dataclasses.replace(safe, outputs=tuple(dataclasses.replace(o, state="unknown") for o in safe.outputs)))
    assert row.reading.text() == "off" and "safe:" not in says(row) + says(io_panel.outputs["fan"])


def test_the_colours_mean_the_same_as_on_the_other_tabs(io_panel):
    """Green is only what is on."""
    row = io_panel.outputs["dut_power"]

    def fill(text: str) -> str:
        return next(b for b in seen(row, QPushButton) if b.text() == text).styleSheet().split("checked")[-1]
    assert colours.LIVE_FILL not in fill("off") and colours.LIVE_FILL in fill("on")


@pytest.mark.parametrize("dark", [True, False])
def test_words_that_warn_are_amber_and_those_of_a_failure_red(io_panel, dark):
    io_panel.apply_theme(dark)
    row = io_panel.outputs["fan"]
    io_panel.show_view(view(fan=40.0, t_board=Reading("t_board", None, "degC", "open")))
    row.fail("the board said: out of range")
    assert colours.text("amber", dark) in row.away.styleSheet() and colours.text("red", dark) in row.failure.styleSheet()
    assert colours.text("red", dark) in io_panel.inputs["t_board"].reading.styleSheet()
    io_panel.show_view(view(t_board=24.6))
    assert colours.text("red", dark) not in io_panel.inputs["t_board"].reading.styleSheet()


def test_a_failure_stays_until_the_next_change_of_that_output(io_panel):
    power, fan = io_panel.outputs["dut_power"], io_panel.outputs["fan"]
    fan.field.setText("40")
    press(fan, "Set")
    answers(io_panel, error="the board said: out of range")
    press(power, "on")
    answers(io_panel, "on")
    io_panel.show_view(view(dut_power="on"))
    assert "out of range" in says(fan) and "out of range" not in says(power)
    press(fan, "Set")
    assert "out of range" not in says(fan)


def test_the_answer_to_an_earlier_click_does_not_take_away_what_is_said_about_a_later_one(io_panel):
    row = io_panel.outputs["dut_power"]
    press(row, "on")
    press(row, "off")
    io_panel.show_done(Done(1, "dut_power", None, "no contact"))
    assert "setting off…" in says(row) and "no contact" not in says(row)
    io_panel.show_done(Done(2, "dut_power", "off"))
    assert "setting" not in says(row) and "no contact" not in says(row)


def test_what_another_program_controls_is_asked_about_and_is_no_failure(io_panel, qtbot):
    press(io_panel.outputs["dut_power"], "on")
    with qtbot.waitSignal(io_panel.busy) as came:
        answers(io_panel, error="Bench fixture is controlled by ripple_test.py (process 4120).", held=True)
    assert came.args == ["dut_power"] and "controlled" not in says(io_panel.outputs["dut_power"])
    assert "setting" not in says(io_panel.outputs["dut_power"])


# ---- when nothing can be changed -----------------------------------------------------------------------------------
@pytest.mark.parametrize("why,shown", [
    ("locked", view(lock=Lock("ripple_test.py", AT))), ("no contact", view(contact="lost", lost_since=AT)),
    ("not connected", None)])
def test_nothing_can_be_set_then_and_it_says_why(io_panel, qtbot, why, shown):
    io_panel.show_view(shown)
    power, fan, move = io_panel.outputs["dut_power"], io_panel.outputs["fan"], io_panel.commands["move"]
    for row in (power, fan, move):
        for button in seen(row, QPushButton):
            assert not button.isEnabled() and why in button.toolTip()
    fan.field.setText("40")
    qtbot.keyClick(fan.field, Qt.Key_Return)
    move.fields["steps"].setText("5")
    qtbot.keyClick(move.fields["steps"], Qt.Key_Return)
    assert io_panel.asked == [] and why in says(fan) and why in says(move)
    assert io_panel.safe_button.isEnabled()
    io_panel.show_view(view())
    assert all(b.isEnabled() and b.toolTip() == "" for row in (power, fan, move) for b in seen(row, QPushButton))


def test_all_safe_asks_for_that_and_nothing_else(io_panel):
    press(io_panel, "All safe")
    assert io_panel.asked == [("all safe", False)]
    answers(io_panel, [SafeStateResult("dut_power", "failed", "no contact with the board"),
                       SafeStateResult("fan", "confirmed")])
    assert "fixture dut_power: MAY NOT BE AT ITS SAFE VALUE. no contact with the board" in io_panel.reason.text()
    press(io_panel, "All safe")
    answers(io_panel, [SafeStateResult("dut_power", "confirmed"), SafeStateResult("fan", "confirmed")])
    assert io_panel.reason.text() == ""


def test_after_all_safe_it_names_what_somebody_has_to_look_at(io_panel):
    press(io_panel, "All safe")
    answers(io_panel, [SafeStateResult("dut_power", "unconfirmed", ""), SafeStateResult("fan", "confirmed", "")])
    assert io_panel.reason.text() == ("fixture dut_power: was told to go to its safe value and cannot report itself: "
                                      "look at it")
    assert colours.text("amber", True) in io_panel.reason.styleSheet()


def test_all_safe_that_failed_as_a_whole_is_said_too(io_panel):
    press(io_panel, "All safe")
    answers(io_panel, error="lost connection to the service")
    assert "MAY NOT BE AT THEIR SAFE VALUES" in io_panel.reason.text() and "lost connection" in io_panel.reason.text()


def test_what_was_on_its_way_when_the_tab_was_left_is_not_shown(io_panel):
    io_panel.set_looking(False)
    io_panel.show_watched(Watched(view(fan=40.0), (), 0))
    assert io_panel.outputs["fan"].reading.text() == "UNKNOWN"
    io_panel.set_looking(True)
    io_panel.show_watched(Watched(view(fan=40.0), (), 0))
    assert io_panel.outputs["fan"].reading.text() == "40 %"


# ---- inputs --------------------------------------------------------------------------------------------------------
def test_a_number_with_limits_has_a_bar(io_panel):
    row = io_panel.inputs["t_board"]
    io_panel.show_view(view(t_board=55.0, lid="closed"))
    assert row.reading.text() == "55 °C" and row.bar.part == 0.5 and "-40 to 150" in says(row)
    assert io_panel.inputs["lid"].bar is None and io_panel.inputs["lid"].reading.text() == "closed"
    assert io_panel.outputs["fan"].bar.part == 1.0


def test_degrees_are_written_as_on_the_other_tabs(make_panel):
    panel = make_panel(outputs={"bath": {**described()["outputs"]["fan"], "unit": "degC"}},
                       reads=[{"send": "STATUS?", "reply": "FAN={bath} T={t_board} LID={lid}"}])
    row = panel.outputs["bath"]
    assert row.reading.text() == "100 °C" and "°C" in says(row) and "degC" not in says(panel)
    row.field.setText("300")
    press(row, "Set")
    assert row.failure.text() == "bath must be 0 to 100 °C"


def test_one_without_limits_has_none(make_panel):
    panel = make_panel(inputs={"t_board": {"unit": "degC"}, "lid": described()["inputs"]["lid"]})
    panel.show_view(view(panel.profile, t_board=24.6))
    assert panel.inputs["t_board"].bar is None and panel.inputs["t_board"].reading.text() == "24.6 °C"


def test_a_fault_is_a_word_and_never_a_number(io_panel):
    row = io_panel.inputs["t_board"]
    io_panel.show_view(view(t_board=24.6))
    io_panel.show_view(view(t_board=Reading("t_board", None, "degC", "open")))
    assert row.reading.text() == "open" and row.bar.part is None


def test_what_is_too_old_is_not_shown_as_the_value_of_now(io_panel):
    row = io_panel.inputs["t_board"]
    io_panel.show_view(view(t_board=24.6))
    io_panel.show_view(view(t_board=Reading("t_board", None, "degC", "stale", at=5.0)))
    assert row.reading.text() == "stale" and row.bar.part is None
    io_panel.show_view(view())                                  # (nothing has come yet)
    assert row.reading.text() == "–"


# ---- commands ------------------------------------------------------------------------------------------------------
def test_a_command_has_a_field_for_each_parameter_and_run(io_panel):
    row = io_panel.commands["move"]
    row.fields["steps"].setText("200")
    press(row, "Run")
    assert io_panel.asked == [("move", {"steps": 200.0})] and io_panel.worker.what == ["the command move"]


@pytest.mark.parametrize("typed", ["", "9000", "far"])
def test_a_parameter_that_is_missing_or_wrong_is_said_in_the_row(io_panel, typed):
    row = io_panel.commands["move"]
    row.fields["steps"].setText(typed)
    press(row, "Run")
    assert io_panel.asked == [] and "steps must be -5000 to 5000" in says(row)


def test_the_values_of_its_reply_stand_beside_it(make_panel):
    panel = make_panel(actions={"version": {"send": "VERSION?", "reply": "v{version} {built}"}})
    row = panel.commands["version"]
    press(row, "Run")
    assert panel.asked == [("version", {})] and "running…" in says(row)
    answers(panel, {"version": "1.3", "built": "Dec20"})
    assert "version = 1.3, built = Dec20" in says(row) and "running" not in says(row)
    press(row, "Run")
    assert "1.3" not in says(row)


def test_one_that_answers_nothing_says_that_it_is_done(io_panel):
    row = io_panel.commands["move"]
    row.fields["steps"].setText("5")
    press(row, "Run")
    answers(io_panel, {})
    assert "done at " in says(row)
    press(row, "Run")
    answers(io_panel, error="the board said: the door is open")
    assert "the door is open" in says(row) and "done at" not in says(row)


def test_it_runs_once_and_not_again_before_it_is_done(io_panel, qtbot):
    row = io_panel.commands["move"]
    row.fields["steps"].setText("5")
    press(row, "Run")
    press(row, "Run")
    qtbot.keyClick(row.fields["steps"], Qt.Key_Return)
    io_panel.show_view(view())
    assert len(io_panel.asked) == 1 and not row.run_button.isEnabled()
    answers(io_panel, {})
    press(row, "Run")
    assert len(io_panel.asked) == 2


def test_a_parameter_with_names_is_a_list(make_panel):
    panel = make_panel(actions={"turn": {"send": "TURN {way}", "reply": "OK", "params": {"way": {"values": {"left": 0,
                                                                                                         "right": 1}}}}})
    row = panel.commands["turn"]
    press(row, "Run")
    assert panel.asked == [] and "choose a value for way first" in says(row)
    row.fields["way"].setCurrentText("right")
    press(row, "Run")
    assert panel.asked == [("turn", {"way": "right"})]


# ---- the panel as a whole ------------------------------------------------------------------------------------------
def test_there_is_a_card_for_each_kind_and_no_empty_one(make_panel):
    assert boxes(make_panel()) == ["Outputs", "Inputs", "Commands"]
    assert boxes(make_panel(actions=None)) == ["Outputs", "Inputs"]
    only = make_panel(outputs=None, keepalive=None, actions=None,
                      reads=[{"send": "STATUS?", "reply": "T={t_board} LID={lid}"}])
    assert boxes(only) == ["Inputs"]
    assert "safe" not in says(only).replace(WARNING, "") and "All safe" not in buttons(only)     # (there is nothing that could be)


def test_fifty_channels_are_scrolled_and_the_head_stays(make_panel):
    names = [f"probe_{n}" for n in range(50)]
    panel = make_panel(inputs=dict.fromkeys(names, {"unit": "degC"}), actions=None,
                       reads=[{"send": "S", "reply": "K1={dut_power} FAN={fan}"},
                              {"send": "P", "reply": " ".join(f"{{{n}}}" for n in names)}])
    QApplication.processEvents()
    bar, head = panel.scroll.verticalScrollBar(), panel.safe_button
    assert bar.maximum() > 0 and panel.height() == 600
    before = head.mapTo(panel, QPoint(0, 0))
    bar.setValue(bar.maximum())
    QApplication.processEvents()
    last = panel.inputs[names[-1]]
    assert head.mapTo(panel, QPoint(0, 0)) == before and 0 < last.mapTo(panel, QPoint(0, 0)).y() < panel.height()


def test_the_head_names_the_board_and_says_what_happens_if_this_pc_fails(make_panel):
    assert "Bench fixture (Mega) | fixture · COM7" in says(make_panel())
    assert "goes safe by itself after 2 s" in says(make_panel())
    assert "goes safe by itself after 0.5 s" in says(make_panel(timeout_s=0.5))
    assert "stays on if this PC fails" in says(make_panel(keepalive=None))


@pytest.mark.parametrize("shown,colour,words", [
    (view(), "green", "connected"),
    (view(controller="a#1", controller_name="ripple_test.py", controller_pid=OTHER_PID), "green",
     "connected, controlled by ripple_test.py"),
    (view(lock=Lock("ripple_test.py", AT)), "amber", "locked by the Safe State of ripple_test.py at 12:04:31"),
    (view(contact="lost", lost_since=AT), "red", "no contact since 12:04:31"),
    (view(contact="closed"), "grey", "connecting…"), (None, "grey", "connecting…")])
def test_the_dot_and_the_words(io_panel, shown, colour, words):
    io_panel.show_view(shown)
    assert io_panel.state() == (colour, words) and words in says(io_panel)


def test_a_window_does_not_name_itself_as_the_program_in_control(io_panel):
    io_panel.show_view(view(controller="a#1", controller_name="MetriDeck", controller_pid=os.getpid()))
    assert io_panel.state() == ("green", "connected")


def test_what_the_service_has_to_say_about_the_board_is_there(io_panel):
    io_panel.show_view(view(note="Device 2 has not answered since 12:01:00."))
    assert io_panel.reason.text() == "Device 2 has not answered since 12:01:00." and io_panel.reason.isVisible()
    io_panel.show_view(view())
    assert not io_panel.reason.isVisible()


def test_what_cannot_be_connected_says_why(io_panel):
    io_panel.show_failure("The MetriDeck service is not running or cannot be reached.")
    assert io_panel.state() == ("red", "not connected") and "service is not running" in io_panel.reason.text()
    assert io_panel.outputs["dut_power"].reading.text() == "UNKNOWN"
    io_panel.show_view(view())
    assert io_panel.state() == ("green", "connected") and not io_panel.reason.isVisible()


def test_a_locked_board_is_enabled_again_as_it_was_shown_when_the_button_went_down(io_panel, qtbot):
    assert "Enable again" not in buttons(io_panel)
    io_panel.show_view(view(lock=Lock("MetriDeck", AT), stop_revision=2 ** 47))
    qtbot.mousePress(io_panel.enable_button, Qt.LeftButton)
    io_panel.show_view(view(lock=Lock("ripple_test.py", AT), stop_revision=2 ** 47 + 1))
    qtbot.mouseRelease(io_panel.enable_button, Qt.LeftButton)
    assert io_panel.asked == [("rearm", 2 ** 47)]
    answers(io_panel, error="there has been another Safe State since: look again")
    assert "look again" in io_panel.reason.text()


def test_disconnect_and_connect(io_panel):
    press(io_panel, "Disconnect")
    assert io_panel.asked == [("let go",)] and io_panel.state() == ("green", "connected")
    answers(io_panel, error="fixture stays connected: dut_power is not at its safe value")
    assert "dut_power is not at its safe value" in io_panel.reason.text() and "Disconnect" in buttons(io_panel)
    press(io_panel, "Disconnect")
    answers(io_panel)
    io_panel.show_view(view())                                  # (it was on its way)
    assert io_panel.state() == ("grey", "not connected") and io_panel.reason.text() == ""
    assert "Connect" in buttons(io_panel) and "Disconnect" not in buttons(io_panel)
    press(io_panel, "Connect")
    assert io_panel.asked[-1] == ("connect",) and io_panel.state() == ("grey", "connecting…")
    io_panel.show_view(view())
    assert io_panel.state() == ("green", "connected") and "Disconnect" in buttons(io_panel)


def error(why: str, wanted: str = "", at: float = AT, count: int = 1) -> ErrorEntry:
    return ErrorEntry(at, "fan", wanted, "FAN 140", "ERR out of range", why, count, at)


def test_the_last_error_stands_at_the_bottom(io_panel):
    assert "Last error" not in says(io_panel)
    last = error("the board said: out of range", "fan = 140")
    io_panel.show_view(view(last_error=last, error_count=3))
    assert "Last error" in says(io_panel) and "12:04:31: fan = 140: the board said: out of range" in io_panel.last_error.full
    assert io_panel.state() == ("green", "connected")           # (it was long ago)
    io_panel.show_view(view(last_error=error("no answer", at=time.time() - 5), error_count=4))
    assert io_panel.state() == ("amber", "has an error")


def test_all_errors_are_in_a_window_of_their_own(io_panel):
    io_panel.show_view(view(last_error=error("no answer"), error_count=2))
    press(io_panel, "All errors…")
    assert io_panel.asked == [("errors",)]
    answers(io_panel, [error("out of range", "fan = 140", count=3), error("no answer")])
    window = io_panel.errors_window
    text = seen(window, QPlainTextEdit)[0].toPlainText()
    assert window.isVisible() and not window.isModal() and text.count("\n") == 1
    assert "fan = 140: out of range  [sent: FAN 140]  [received: ERR out of range]  3 times since" in text.splitlines()[0]
    press(window, "Close")
    assert not window.isVisible()


def test_a_changed_description_brings_new_rows(io_panel):
    io_panel.set_profile(profile(outputs={**described()["outputs"], "k2": {"send": "K2 {value}", "reply": "OK", "safe": "off",
                                                                         "values": {"off": 0, "on": 1}, "readback": "none"}}))
    assert list(io_panel.outputs) == ["dut_power", "fan", "k2"]
    io_panel.show_view(view(io_panel.profile, k2="on"))
    QApplication.processEvents()
    assert io_panel.outputs["k2"].reading.text() == "on" and boxes(io_panel) == ["Outputs", "Inputs", "Commands"]


@pytest.mark.parametrize("width", [700, 1000, 1280])
def test_everything_can_be_read(make_panel, fonts, width):  # noqa: F811
    panel = make_panel(**with_modes())
    panel.setFont(fonts)
    panel.resize(width, 600)
    panel.show_view(view(panel.profile, dut_power=None, fan=40.0, mode="heat", t_board=-24.75, lid="open",
                         lock=Lock("ripple_test.py", AT), note="Safe State by ripple_test.py at 12:04:31.",
                         last_error=error("the board said: out of range", "fan = 140")))
    panel.outputs["fan"].fail("the board said: out of range")
    QApplication.processEvents()
    assert cut(panel) == [] and "…" not in panel.words.text() + panel.timer.text() + panel.last_error.text()


def test_what_is_read_stands_in_columns(make_panel, fonts):  # noqa: F811
    panel = make_panel()
    panel.setFont(fonts)
    panel.show_view(view(dut_power="on", fan=40.0, t_board=24.6, lid="closed"))
    QApplication.processEvents()
    rows = [*panel.outputs.values(), *panel.inputs.values()]
    assert len({row.reading.mapTo(panel, QPoint(0, 0)).x() for row in rows}) == 1
    before = [(row.reading.x(), row.reading.width()) for row in rows]
    panel.show_view(view(dut_power=None, fan=100.0, t_board=-39.875, lid="open"))
    QApplication.processEvents()
    assert [(row.reading.x(), row.reading.width()) for row in rows] == before


def test_a_long_name_of_a_board_is_shortened_and_can_be_read_in_full(make_panel):
    name = "Climate chamber fixture, second floor, revision C (Arduino Mega 2560)"
    panel = make_panel(display_name=name)
    title = next(label for label in seen(panel, QLabel) if label.toolTip() == name)
    assert title.text().startswith("Climate chamber fixture") and title.text().endswith("…") and len(title.text()) <= 40


# ---- its description file ------------------------------------------------------------------------------------------
@pytest.fixture
def opened(monkeypatch):
    """The files that were opened in whatever program there is for them; `opened.works`: there is one."""
    class Opened(list):
        works = True
    files = Opened()
    monkeypatch.setattr("metrideck.desk.io_panel.QDesktopServices.openUrl",
                        lambda url: files.append(url.toLocalFile()) or files.works)
    return files


def choose(panel: IoPanel, entry: str) -> None:
    next(a for a in panel.more_button.menu().actions() if a.text() == entry).trigger()


def test_edit_file_opens_it(qtbot, opened, tmp_path):
    (tmp_path / "fixture.yaml").write_text(TEXT, "utf-8")
    panel = IoPanel(CONFIG, Asked())
    qtbot.addWidget(panel)
    assert not panel.more_button.isEnabled(), "(nobody knows its file yet)"
    panel.set_profile(load_io_profile(tmp_path / "fixture.yaml"))
    choose(panel, "Edit file")
    assert [Path(f) for f in opened] == [tmp_path / "fixture.yaml"]


def test_no_program_opens_it(io_panel, opened):
    opened.works = False
    choose(io_panel, "Edit file")
    assert io_panel.profile.source in io_panel.reason.text()


def test_it_says_that_the_file_has_changed_and_asks_for_the_new_one(io_panel):
    assert "Its description file has changed." not in says(io_panel) and "Use the new file" not in buttons(io_panel)
    io_panel.show_file_changed(True)
    assert "Its description file has changed." in says(io_panel)
    press(io_panel, "Use the new file")
    assert io_panel.worker.what == ["the new file"]
    answers(io_panel, error="fixture.yaml: dut_power: safe must be one of off, on")
    assert "safe must be one of off, on" in io_panel.reason.text() and "Use the new file" in buttons(io_panel)
    io_panel.show_file_changed(False)
    assert "Its description file has changed." not in says(io_panel) and "Use the new file" not in buttons(io_panel)


def test_a_board_that_is_disconnected_takes_the_new_file_by_itself_later(io_panel):
    io_panel.show_file_changed(True)
    press(io_panel, "Disconnect")
    answers(io_panel)
    assert "Use the new file" not in buttons(io_panel)
    press(io_panel, "Connect")
    assert "Use the new file" in buttons(io_panel)
