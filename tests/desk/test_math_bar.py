"""The math bar under a plot: chips, + Math and the math editor (Qt offscreen)."""
import os
from datetime import datetime

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from metrideck.desk.math_bar import MathEditor  # noqa: E402
from metrideck.desk.plot import WaveformView  # noqa: E402
from metrideck.waveform import Capture, Trace  # noqa: E402

from .conftest import make_capture  # noqa: E402


def _def(mid, op, *args, **params):
    expr = {"op": op, "args": [{"math": a} if isinstance(a, str) else {"ch": a} for a in args]}
    if params:
        expr["params"] = params
    return {"id": mid, "expr": expr}


def _view(qtbot, cap=None):
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(cap or make_capture())
    return v


def _mixed_capture():
    return Capture({
        1: Trace(1, np.array([1.0, 2.0, 3.0]), 1e6, 1.0, 0.0, unit="V"),
        2: Trace(2, np.array([0.5, 1.0, 1.5]), 1e6, 1.0, 0.0, unit="A"),
    }, True, datetime(2026, 12, 7))


def _intercept(view):
    """Capture the editors the bar creates (they are opened non-modally, so tests can drive them)."""
    made = []
    bar = view.math_bar
    orig = bar.make_editor

    def factory(*a, **k):
        ed = orig(*a, **k)
        made.append(ed)
        return ed

    bar.make_editor = factory
    return made


def test_add_math_presets_subtract(qtbot):
    v = _view(qtbot)
    made = _intercept(v)
    got = []
    v.math_changed.connect(got.append)
    v.math_bar.add_button.click()
    assert made == []
    assert len(got) == 1
    assert got[0] == [{"id": "M1", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}}]
    assert v.math() == got[0]
    assert "M1" in v.math_bar.chips
    assert v.math_bar.chips["M1"].toggle.text().startswith("M1  CH1 − CH2")


def test_cancel_changes_nothing(qtbot):
    v = _view(qtbot)
    v.set_math([_def("M1", "sub", 1, 2)])
    made = _intercept(v)
    got = []
    v.math_changed.connect(got.append)
    v.math_bar.chips["M1"].menu_button.click()
    assert len(made) == 1
    made[0].reject()
    assert got == [] and v.math() == [_def("M1", "sub", 1, 2)]


def test_add_disabled_at_four(qtbot):
    v = _view(qtbot)
    assert v.math_bar.add_button.isEnabled()
    v.set_math([_def(m, "neg", 1) for m in ("M1", "M2", "M3", "M4")])
    assert not v.math_bar.add_button.isEnabled()
    assert v.math_bar.add_button.toolTip() == "Up to four math channels"


def test_remove_blocked_when_referenced(qtbot):
    v = _view(qtbot)
    v.set_math([_def("M1", "sub", 1, 2), _def("M2", "integrate", "M1")])
    ed = MathEditor("M1", v.math()[0], v.math(), {1: ("CH1", "V"), 2: ("CH2", "V")})
    qtbot.addWidget(ed)
    assert not ed.remove_button.isEnabled()
    assert ed.remove_button.toolTip() == "M2 uses M1"
    ed2 = MathEditor("M2", v.math()[1], v.math(), {1: ("CH1", "V"), 2: ("CH2", "V")})
    qtbot.addWidget(ed2)
    assert ed2.remove_button.isEnabled()


def test_remove_returns_none_and_removes(qtbot):
    v = _view(qtbot)
    v.set_math([_def("M1", "sub", 1, 2)])
    made = _intercept(v)
    got = []
    v.math_changed.connect(got.append)
    v.math_bar.chips["M1"].menu_button.click()
    made[0].remove_button.click()
    assert made[0].result() is None
    assert got == [[]] and v.math() == []


def test_stale_removal_clears_edit_anchor(qtbot):
    """M1 is gone while its editor is open (a rollover): the stale editor's removal of the absent id
    frees the edit anchor, so the next + Math click is not rejected as a stale edit."""
    v = _view(qtbot)
    v.set_math([_def("M1", "sub", 1, 2)])
    made = _intercept(v)
    rejected, got = [], []
    v.math_bar.edit_rejected.connect(lambda: rejected.append(True))
    v.math_changed.connect(got.append)       # attached before the stale Remove click: it must stay silent
    v.math_bar.chips["M1"].menu_button.click()
    assert len(made) == 1
    v.set_math([])                        # the capture rolls over: M1 is gone
    made[0].remove_button.click()         # the stale editor removes the absent id
    assert rejected == [True] and got == []   # the edit anchor is freed, and nothing was written
    v.math_bar.add_button.click()         # the next + Math works
    assert [d["id"] for d in v.math()] == ["M1"] and len(got) == 1


def test_unit_mismatch_pair_disabled(qtbot):
    v = _view(qtbot, _mixed_capture())
    ed = MathEditor("M1", None, [], {1: ("CH1", "V"), 2: ("CH2", "A")})
    qtbot.addWidget(ed)
    ed.function_combo.setCurrentIndex(ed.function_combo.findData("add"))
    second = ed.input_combos[1]
    assert ed.input_combos[0].currentIndex() == 0
    item = second.model().item(1)
    assert second.itemText(1) == "CH2"
    assert not item.isEnabled()
    assert "different units" in item.toolTip()
    assert second.model().item(0).isEnabled()


def test_chip_toggle_hides_curve(qtbot):
    v = _view(qtbot)
    v.set_math([_def("M1", "sub", 1, 2)])
    chip = v.math_bar.chips["M1"]
    assert chip.toggle.isChecked() and v.math_visible("M1")
    chip.toggle.click()
    assert v.math_visible("M1") is False
    v.set_math_visible("M1", True)
    assert chip.toggle.isChecked()


def test_unavailable_chip_disabled_with_reason(qtbot):
    v = _view(qtbot, _mixed_capture())
    v.set_math([_def("M1", "sub", 1, 2)])
    chip = v.math_bar.chips["M1"]
    assert not chip.toggle.isEnabled()
    assert chip.toggle.toolTip() == "CH1 and CH2 are in different units"


def test_not_editable_hides_all_math_controls_and_shows_curves(qtbot):
    v = _view(qtbot)
    v.set_math([_def("M1", "sub", 1, 2)])
    v.show()
    v.set_math_visible("M1", False)
    v.set_math_editable(False)
    assert not v.math_bar.isVisible()
    assert not v.math_bar.add_button.isVisible()
    assert not v.math_bar.chips["M1"].toggle.isVisible()
    assert not v._math_label.isVisible()
    assert v.math_visible("M1") and v._math_curves["M1"].isVisible()
    v.set_math_editable(True)
    assert v.math_bar.add_button.isVisible()
    assert v.math_bar.chips["M1"].menu_button.isVisible()


def test_fc_accepts_suffix(qtbot):
    ed = MathEditor("M1", None, [], {1: ("CH1", "V"), 2: ("CH2", "V")})
    qtbot.addWidget(ed)
    ed.function_combo.setCurrentIndex(ed.function_combo.findData("lowpass"))
    ed.fc_edit.setText("1k")
    ed.accept()
    assert ed.result()["expr"]["params"]["fc"] == 1000.0
    assert ed.result()["expr"]["op"] == "lowpass"


def test_invalid_number_blocks_ok(qtbot):
    ed = MathEditor("M1", None, [], {1: ("CH1", "V")})
    qtbot.addWidget(ed)
    ed.function_combo.setCurrentIndex(ed.function_combo.findData("scale"))
    ed.a_edit.setText("abc")
    assert not ed.ok_button.isEnabled()
    ed.a_edit.setText("2")
    assert ed.ok_button.isEnabled()


def test_swap_inputs_and_label_and_scale(qtbot):
    ed = MathEditor("M1", _def("M1", "sub", 1, 2), [], {1: ("CH1", "V"), 2: ("CH2", "V")})
    qtbot.addWidget(ed)
    ed.swap_button.click()
    ed.label_edit.setText("diff")
    ed.accept()
    assert ed.result() == {"id": "M1", "label": "diff",
                           "expr": {"op": "sub", "args": [{"ch": 2}, {"ch": 1}]}}


def test_inputs_offer_lower_math_only(qtbot):
    math = [_def("M1", "sub", 1, 2), _def("M2", "neg", "M1"), _def("M3", "neg", 1)]
    ed = MathEditor("M2", math[1], math, {1: ("CH1", "V"), 2: ("CH2", "V")})
    qtbot.addWidget(ed)
    texts = [ed.input_combos[0].itemText(i) for i in range(ed.input_combos[0].count())]
    assert texts == ["CH1", "CH2", "M1"]
    assert ed.input_combos[0].currentText() == "M1"


def test_unknown_op_kept_verbatim(qtbot):
    d = {"id": "M1", "expr": {"op": "fft", "args": [{"ch": 1}], "params": {"w": 3}}, "label": "x"}
    ed = MathEditor("M1", d, [d], {1: ("CH1", "V")})
    qtbot.addWidget(ed)
    ed.accept()
    assert ed.result() == d


def test_missing_operand_is_kept_not_replaced(qtbot):
    d = _def("M1", "sub", 1, 2)
    ed = MathEditor("M1", d, [d], {1: ("CH1", "V")})
    qtbot.addWidget(ed)
    ed.label_edit.setText("x")
    ed.accept()
    assert ed.result()["expr"]["args"] == [{"ch": 1}, {"ch": 2}]
    # the stored-but-missing entry is shown disabled; choosing another input is a normal edit
    ed2 = MathEditor("M1", d, [d], {1: ("CH1", "V")})
    qtbot.addWidget(ed2)
    assert not ed2.input_combos[1].model().item(1).isEnabled()
    ed2.input_combos[1].setCurrentIndex(0)
    assert ed2.result() is None and ed2.ok_button.isEnabled()


def test_mismatched_stored_pair_is_kept(qtbot):
    d = _def("M1", "add", 1, 2)
    ed = MathEditor("M1", d, [d], {1: ("CH1", "V"), 2: ("CH2", "A")})
    qtbot.addWidget(ed)
    assert ed.input_combos[1].currentData() == 2
    ed.label_edit.setText("x")
    ed.accept()
    assert ed.result()["expr"]["args"] == [{"ch": 1}, {"ch": 2}]


def test_changed_pair_to_mismatch_refused(qtbot):
    ed = MathEditor("M1", _def("M1", "add", 1, 1), [], {1: ("CH1", "V"), 2: ("CH2", "A")})
    qtbot.addWidget(ed)
    ed.input_combos[1].setCurrentIndex(1)      # CH2 (A): disabled for programmatic selection too
    assert not ed.ok_button.isEnabled()


def test_untouched_numbers_round_trip(qtbot):
    d = _def("M1", "scale", 1, a=1.23456789, b=-0.000123456789, unit="V")
    ed = MathEditor("M1", d, [d], {1: ("CH1", "V")})
    qtbot.addWidget(ed)
    ed.label_edit.setText("x")
    ed.accept()
    p = ed.result()["expr"]["params"]
    assert p["a"] == 1.23456789 and p["b"] == -0.000123456789


def test_overflowing_number_refused(qtbot):
    ed = MathEditor("M1", None, [], {1: ("CH1", "V")})
    qtbot.addWidget(ed)
    ed.function_combo.setCurrentIndex(ed.function_combo.findData("lowpass"))
    for text in ("1e309", "-1e309"):
        ed.fc_edit.setText(text)
        assert not ed.ok_button.isEnabled()
    ed.function_combo.setCurrentIndex(ed.function_combo.findData("scale"))
    ed.a_edit.setText("1e309")
    assert not ed.ok_button.isEnabled()
    ed.a_edit.setText("2")
    assert ed.ok_button.isEnabled()


def test_changing_one_operand_of_a_stored_pair_to_a_mismatch_refused(qtbot):
    d = _def("M1", "sub", 1, 2)
    ed = MathEditor("M1", d, [d], {1: ("CH1", "V"), 2: ("CH2", "V"), 3: ("CH3", "A")})
    qtbot.addWidget(ed)
    assert ed.ok_button.isEnabled()
    ed.input_combos[0].setCurrentIndex(ed.input_combos[0].findData(3))
    assert not ed.ok_button.isEnabled()
    ed.input_combos[0].setCurrentIndex(ed.input_combos[0].findData(1))
    assert ed.ok_button.isEnabled()


def test_changing_the_second_to_a_missing_operand_refused(qtbot):
    d = _def("M1", "sub", 1, 2)
    ed = MathEditor("M1", d, [d], {1: ("CH1", "V"), 3: ("CH3", "V")})
    qtbot.addWidget(ed)
    assert ed.ok_button.isEnabled()                       # unchanged
    ed.input_combos[0].setCurrentIndex(ed.input_combos[0].findData(3))
    assert not ed.ok_button.isEnabled()                   # CH3 − CH2 uses a missing CH2


def test_saved_non_finite_parameter_opens_and_blocks_ok(qtbot):
    d = _def("M1", "scale", 1, a=1e309, b=0, unit="")
    ed = MathEditor("M1", d, [d], {1: ("CH1", "V")})
    qtbot.addWidget(ed)
    assert ed.a_edit.text() == "inf"
    assert not ed.ok_button.isEnabled()
    ed.a_edit.setText("2")
    assert ed.ok_button.isEnabled()


def test_swap_with_a_missing_operand(qtbot):
    d = _def("M1", "sub", 1, 2)
    ed = MathEditor("M1", d, [d], {1: ("CH1", "V")})
    qtbot.addWidget(ed)
    ed.swap_button.click()
    assert [c.currentData() for c in ed.input_combos] == [2, 1]
    ed.swap_button.click()
    assert [c.currentData() for c in ed.input_combos] == [1, 2]
    ed.label_edit.setText("x")
    ed.accept()
    assert ed.result()["expr"]["args"] == [{"ch": 1}, {"ch": 2}]


def test_switching_saved_mul_to_add_on_mismatched_units_disables_ok(qtbot):
    d = _def("M1", "mul", 1, 2)
    ed = MathEditor("M1", d, [d], {1: ("CH1", "V"), 2: ("CH2", "A")})
    qtbot.addWidget(ed)
    assert ed.ok_button.isEnabled()
    ed.function_combo.setCurrentIndex(ed.function_combo.findData("add"))
    assert not ed.ok_button.isEnabled()
    assert "different units" in ed.error_label.text()


def test_checked_chip_width_fits_bold_text(qtbot):
    from PySide6.QtGui import QFont, QFontMetrics
    from PySide6.QtWidgets import QApplication

    v = _view(qtbot)
    v.resize(900, 500)
    v.show()
    d = {"id": "M4", "expr": {"op": "scale", "args": [{"ch": 1}], "params": {"a": 10, "b": 0, "unit": "A"}}}
    long_d = {"id": "M1", "label": "very long custom math channel name", "expr": {"op": "neg", "args": [{"ch": 1}]}}
    v.set_math([long_d, d])
    QApplication.processEvents()
    chip = v.math_bar.chips["M4"]
    bf = QFont(chip.toggle.font())
    bf.setWeight(QFont.Weight.Bold)
    text_w = QFontMetrics(bf).horizontalAdvance(chip.toggle.text())
    assert chip.toggle.sizeHint().width() >= text_w + 16
    assert chip.toggle.width() >= text_w + 16
    long_chip = v.math_bar.chips["M1"]
    assert long_chip.toggle.maximumWidth() <= 240
    assert "very long custom math channel name" in long_chip.toggle.toolTip()


def test_add_dialog_hides_remove_and_shortens_placeholder(qtbot):
    ed = MathEditor("M1", None, [], {1: ("CH1", "V")})
    qtbot.addWidget(ed)
    assert ed.remove_button.isHidden()
    assert ed.label_edit.placeholderText() == "empty = generated name"
