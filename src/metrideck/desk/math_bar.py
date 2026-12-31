"""The controls under a plot for math channels: one chip per channel, a "+ Math" button and the editor.

Everything here edits the saved (JSON) definitions as plain dicts and hands the new list to whoever owns
them (`WaveformView.edit_math`). Nothing here talks to an instrument.
"""
from __future__ import annotations

import copy
import math
from typing import Callable

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QFont, QFontMetrics, QStandardItemModel
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
                               QPushButton, QToolButton, QVBoxLayout, QWidget)

from ..units import parse_eng
from .. import colours
from ..records import math_channels as mc

_RICH_INPUTS = dict[int, tuple[str, str]]       # input channel -> (name, unit)


def _name_of(inputs: _RICH_INPUTS) -> Callable[[int], str]:
    return lambda ch: inputs[ch][0] if ch in inputs else f"CH{ch}"


def _unit_resolver(defs: list[mc.MathDef], inputs: _RICH_INPUTS, below: str | None = None):
    """`unit_of(ref)` for the result_unit calls: an input's unit, or a (lower) math channel's result unit."""
    by_id = {d.id: d for d in defs}
    memo: dict[str, str | None] = {}

    def unit_of(ref: int | str) -> str | None:
        if isinstance(ref, int):
            return inputs[ref][1] if ref in inputs else None
        if ref in memo:
            return memo[ref]
        d = by_id.get(ref)
        memo[ref] = None                        # a cycle resolves to unknown
        if d is not None and (below is None or ref < below):
            memo[ref] = mc.result_unit(d, unit_of)
        return memo[ref]

    return unit_of


def _ref_dict(ref: int | str) -> dict:
    return {"ch": ref} if isinstance(ref, int) else {"math": ref}


def _as_ref(arg: object) -> int | str | None:
    if isinstance(arg, dict):
        if isinstance(arg.get("ch"), int) and not isinstance(arg.get("ch"), bool):
            return arg["ch"]
        if isinstance(arg.get("math"), str):
            return arg["math"]
    return None


def _fmt(v: object, default: str) -> str:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return default
    try:
        v = float(v)
    except OverflowError:
        return default
    if not math.isfinite(v):
        return str(v)                           # 'inf' / 'nan': shown so it can be corrected (OK stays blocked)
    return str(int(v)) if v == int(v) and abs(v) < 1e15 else repr(v)      # reads back as the same number


class MathEditor(QDialog):
    """Pick a function, its inputs and settings for one math channel. `result()` is the new definition,
    or None when the channel is to be removed (only after the dialog was accepted)."""

    def __init__(self, mid: str, current: dict | None, math: list[dict], inputs: _RICH_INPUTS,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.mid = mid
        self._current = copy.deepcopy(current) if current is not None else None
        self._inputs = dict(inputs)
        self._result: dict | None = None
        self._removed = False
        self.setWindowTitle(f"Math {mid}")
        defs = mc.parse_defs(math)
        self._unit_of = _unit_resolver(defs, self._inputs, below=mid)
        self._name = _name_of(self._inputs)
        own = mc.parse_defs([current]) if current is not None else []
        cur = own[0] if own and own[0].id == mid else None
        cur_op = cur.op if cur is not None else mc.default_def(mid, {}).op
        self._unknown_op = cur.op if cur is not None and cur.op not in mc.OPS else None
        self._stored_op = cur.op if cur is not None else None
        self._missing: set[int | str] = set()
        self._stored: dict[int, int | str] = {}
        self._lower = [d.id for d in defs if d.id < mid]

        self.function_combo = QComboBox()
        for op, spec in mc.OPS.items():
            self.function_combo.addItem(spec.menu_label, op)
        if self._unknown_op is not None:
            self.function_combo.addItem(f"{self._unknown_op} (made by a newer Scope Desk)", self._unknown_op)
        self.function_combo.setCurrentIndex(max(0, self.function_combo.findData(cur_op)))

        self.input_combos: list[QComboBox] = []
        for _ in range(2):
            combo = QComboBox()
            combo.setModel(QStandardItemModel(combo))
            for ch in sorted(self._inputs):
                combo.addItem(self._inputs[ch][0], ch)
            for m in self._lower:
                combo.addItem(m, m)
            self.input_combos.append(combo)
        self.swap_button = QPushButton("Swap inputs")
        self.a_edit, self.b_edit = QLineEdit("1"), QLineEdit("0")
        self.unit_edit = QLineEdit()
        self.unit_edit.setMaxLength(mc.UNIT_MAX)
        self.unit_edit.setPlaceholderText("same as the input")
        self.fc_edit = QLineEdit()
        self.fc_edit.setPlaceholderText("e.g. 1k")
        self.label_edit = QLineEdit(cur.label if cur is not None else "")
        self.label_edit.setPlaceholderText("empty = generated name")
        self.remove_button = QPushButton("Remove")
        self.remove_button.setVisible(self._current is not None)
        self.error_label = QLabel()
        self.error_label.setWordWrap(True)

        if cur is not None and cur.op in mc.OPS:
            refs = [_as_ref(a) for a in cur.args]
            for ref in refs:                    # a stored operand that is not offered now: kept, but unavailable
                if ref is not None and self.input_combos[0].findData(ref) < 0:
                    self._missing.add(ref)
                    for combo in self.input_combos:
                        combo.addItem(f"{ref if isinstance(ref, str) else self._name(ref)} (not available)", ref)
            for i, (combo, ref) in enumerate(zip(self.input_combos, refs)):
                if ref is not None:
                    combo.setCurrentIndex(combo.findData(ref))
                    self._stored[i] = ref
            p = cur.params
            self.a_edit.setText(_fmt(p.get("a"), "1"))
            self.b_edit.setText(_fmt(p.get("b"), "0"))
            self.fc_edit.setText(_fmt(p.get("fc"), ""))
            u = p.get("unit", "")
            self.unit_edit.setText(u if isinstance(u, str) else "")

        form = QFormLayout()
        self._rows: dict[str, tuple[QLabel, QWidget]] = {}

        def add_row(key: str, text: str, widget: QWidget) -> None:
            lab = QLabel(text)
            form.addRow(lab, widget)
            self._rows[key] = (lab, widget)

        add_row("function", "Function", self.function_combo)
        add_row("in0", "Input", self.input_combos[0])
        add_row("in1", "Second input", self.input_combos[1])
        add_row("swap", "", self.swap_button)
        add_row("a", "Multiply by (a)", self.a_edit)
        add_row("b", "Add (b)", self.b_edit)
        add_row("unit", "Unit", self.unit_edit)
        add_row("fc", "Cutoff (Hz)", self.fc_edit)
        add_row("label", "Name", self.label_edit)

        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.ok_button = self.buttons.button(QDialogButtonBox.Ok)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        row = QHBoxLayout()
        row.addWidget(self.remove_button)
        row.addStretch(1)
        row.addWidget(self.buttons)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(self.error_label)
        lay.addLayout(row)

        if current is None:                      # nothing to remove from a new channel
            self.remove_button.hide()
        users = mc.users_of(defs, mid)
        if users:
            self.remove_button.setEnabled(False)
            self.remove_button.setToolTip(f"{', '.join(users)} uses {mid}")
        self.swap_button.clicked.connect(self._swap)
        self.remove_button.clicked.connect(self._remove)
        self.function_combo.currentIndexChanged.connect(self._on_function)
        self.input_combos[0].currentIndexChanged.connect(self._refresh)
        self.input_combos[1].currentIndexChanged.connect(self._refresh)
        for e in (self.a_edit, self.b_edit, self.unit_edit, self.fc_edit):
            e.textChanged.connect(self._refresh)
        self._refresh()

    # ---- state ---------------------------------------------------------------------------------
    def _op(self) -> str:
        return self.function_combo.currentData()

    def _arity(self) -> int:
        op = self._op()
        return mc.OPS[op].arity if op in mc.OPS else 0

    def _on_function(self) -> None:
        self._refresh()
        if self._arity() == 2:                   # a second input that differs from the first, when it can
            c0, c1 = self.input_combos
            if c1.currentIndex() == c0.currentIndex():
                m = c1.model()
                pick = next((i for i in range(c1.count()) if i != c0.currentIndex() and m.item(i).isEnabled()), None)
                if pick is not None:
                    c1.blockSignals(True)
                    c1.setCurrentIndex(pick)
                    c1.blockSignals(False)
                    self._refresh()

    def _swap(self) -> None:
        c0, c1 = self.input_combos
        a, b = c0.currentData(), c1.currentData()          # by operand, not by row
        c0.blockSignals(True)
        c1.blockSignals(True)
        c0.setCurrentIndex(max(0, c0.findData(b)))
        c1.setCurrentIndex(max(0, c1.findData(a)))
        c0.blockSignals(False)
        c1.blockSignals(False)
        self._refresh()

    def _unit_of_combo(self, combo: QComboBox) -> str | None:
        ref = combo.currentData()
        return self._unit_of(ref) if ref is not None else None

    def _refresh(self, *_: object) -> None:
        op = self._op()
        known = op in mc.OPS
        arity = self._arity()
        params = mc.OPS[op].params if known else ()
        shown = {"function": True, "in0": arity >= 1, "in1": arity == 2, "swap": arity == 2,
                 "a": "a" in params, "b": "b" in params, "unit": "unit" in params, "fc": "fc" in params,
                 "label": True}
        for key, (lab, widget) in self._rows.items():
            lab.setVisible(shown[key])
            widget.setVisible(shown[key])
        # add and subtract need one unit: the second input's mismatching entries are disabled
        c0, c1 = self.input_combos
        first = self._unit_of_combo(c0)
        model = c1.model()
        for i in range(c1.count()):
            item = model.item(i)
            unit = self._unit_of(c1.itemData(i))
            clash = op in ("add", "sub") and first is not None and unit is not None and unit != first
            gone = c1.itemData(i) in self._missing
            item.setEnabled(not clash and not gone)
            item.setToolTip(f"{c0.currentText()} and {c1.itemText(i)} are in different units" if clash
                            else "No longer available" if gone else "")
        m0 = c0.model()
        for i in range(c0.count()):
            gone = c0.itemData(i) in self._missing
            m0.item(i).setEnabled(not gone)
            m0.item(i).setToolTip("No longer available" if gone else "")
        error = self._error()
        self.error_label.setText(error)
        self.ok_button.setEnabled(not error)

    def _numbers(self) -> tuple[dict, str]:
        out: dict = {}
        for key, edit in (("a", self.a_edit), ("b", self.b_edit), ("fc", self.fc_edit)):
            if key not in mc.OPS[self._op()].params:
                continue
            try:
                out[key] = parse_eng(edit.text().strip())
            except ValueError:
                return {}, f"{key}: not a number (examples: 2.5, 500u, 1k)"
            if not math.isfinite(out[key]):
                return {}, f"{key}: too large"
        if "fc" in out and out["fc"] <= 0:
            return {}, "The cutoff must be above 0 Hz"
        return out, ""

    def _error(self) -> str:
        if self._op() not in mc.OPS:
            return ""
        arity = self._arity()
        refs = []
        for i in range(arity):
            combo = self.input_combos[i]
            if combo.currentIndex() < 0:
                return "No input" if i == 0 else "No second input"
            refs.append(combo.currentData())
        stored = [self._stored.get(i) for i in range(arity)]
        if (self._op(), refs) != (self._stored_op, stored):  # a changed op or pairing: every operand available and compatible
            for i, ref in enumerate(refs):
                if ref in self._missing:
                    return f"{self.input_combos[i].currentText()} is not available; pick another input"
            if self._op() in ("add", "sub"):
                u0, u1 = self._unit_of(refs[0]), self._unit_of(refs[1])
                if u0 is not None and u1 is not None and u0 != u1:
                    return (f"{self.input_combos[0].currentText()} and {self.input_combos[1].currentText()} "
                            "are in different units")
        return self._numbers()[1]

    # ---- result --------------------------------------------------------------------------------
    def _build(self) -> dict:
        op = self._op()
        d = copy.deepcopy(self._current) if self._current is not None else {"id": self.mid}
        d["id"] = self.mid
        label = self.label_edit.text().strip()
        if label or "label" in d:
            d["label"] = label
        if op not in mc.OPS:                    # a newer Scope Desk's function: kept as it was
            return d
        spec = mc.OPS[op]
        expr: dict = {"op": op, "args": [_ref_dict(self.input_combos[i].currentData())
                                         for i in range(spec.arity)]}
        if spec.params:
            nums = self._numbers()[0]
            params = {k: nums[k] for k in spec.params if k in nums}
            if "unit" in spec.params:
                params["unit"] = self.unit_edit.text().strip()
            expr["params"] = params
        d["expr"] = expr
        return d

    def result(self) -> dict | None:  # type: ignore[override]
        return self._result

    def accept(self) -> None:
        if self._error():
            return
        self._result = self._build()
        super().accept()

    def _remove(self) -> None:
        if not self.remove_button.isEnabled():
            return
        self._result = None
        self._removed = True
        super().accept()

    @property
    def removed(self) -> bool:
        return self._removed


class _ChipToggle(QPushButton):
    """A checkable button whose `sizeHint` fits bold text (up to _CHIP_MAX_W) without inflating minimumWidth."""

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._preferred_w = 56
        self.setMinimumWidth(56)
        self.setMaximumWidth(_CHIP_MAX_W)

    def sizeHint(self) -> QSize:
        sh = super().sizeHint()
        return QSize(min(_CHIP_MAX_W, max(sh.width(), self._preferred_w)), sh.height())

    def minimumSizeHint(self) -> QSize:
        sh = super().minimumSizeHint()
        return QSize(min(sh.width(), 56), sh.height())


class MathChip(QWidget):
    """One math channel: a checkable show/hide button in its colour, and a menu button that opens its editor."""

    def __init__(self, mid: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.mid = mid
        self.toggle = _ChipToggle(mid)
        self.toggle.setCheckable(True)
        self.toggle.setChecked(True)
        self.menu_button = QToolButton()
        self.menu_button.setText("▾")
        self.menu_button.setToolTip(f"Edit or remove {mid}")
        self.menu_button.setAutoRaise(False)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(self.toggle)
        lay.addWidget(self.menu_button)

    def apply_theme(self, dark: bool) -> None:
        from .plot import _check_button_style
        colour = colours.math_colour(self.mid, dark)
        self.toggle.setStyleSheet(_check_button_style(dark, colour, colour)
                                  + "QPushButton { border-top-right-radius: 0; border-bottom-right-radius: 0; }")
        border = colours.TOGGLE_OFF[dark][2]
        self.menu_button.setStyleSheet(
            f"QToolButton {{ background-color: {colours.WINDOW[dark]}; color: {colours.muted(dark)}; "
            f"border: 1px solid {border}; border-left: none; padding: 4px 4px; "
            f"border-top-right-radius: 3px; border-bottom-right-radius: 3px; }}"
            f"QToolButton:hover {{ background-color: {colours.TOGGLE_HOVER[dark]}; }}")


class MathBar(QWidget):
    changed = Signal(list)                      # the new definitions (saved form) after an edit
    visibility_changed = Signal(str, bool)
    edit_started = Signal()
    edit_rejected = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.chips: dict[str, MathChip] = {}
        self.add_button = QPushButton("+ Math")
        self._math: list[dict] = []
        self._status: dict[str, str | None] = {}
        self._inputs: _RICH_INPUTS = {}
        self._visible: dict[str, bool] = {}
        self._editable = True
        self._dark = True
        self._state_key: object = None
        self.make_editor = MathEditor           # tests replace this to reach the dialog
        self._chips_layout = QHBoxLayout()
        self._chips_layout.setContentsMargins(0, 0, 0, 0)
        self._chips_layout.setSpacing(4)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        lay.addLayout(self._chips_layout)
        lay.addWidget(self.add_button)
        self.add_button.clicked.connect(self._add)
        self._style_add()
        self._refresh_add()

    # ---- state ---------------------------------------------------------------------------------
    def set_state(self, math: list[dict], status: dict[str, str | None], inputs: _RICH_INPUTS,
                  visible: dict[str, bool]) -> None:
        key = (repr(math), repr(sorted(status.items())), repr(sorted(inputs.items())), repr(sorted(visible.items())))
        if key == self._state_key:
            return
        self._state_key = key
        self._math = copy.deepcopy(list(math))
        self._status = dict(status)
        self._inputs = dict(inputs)
        self._visible = dict(visible)
        defs = mc.parse_defs(self._math)
        ids = [d.id for d in defs]
        for mid in [m for m in self.chips if m not in ids]:
            chip = self.chips.pop(mid)
            self._chips_layout.removeWidget(chip)
            chip.hide()
            chip.setParent(None)
            chip.deleteLater()
        unit_of = _unit_resolver(defs, self._inputs)
        name_of = _name_of(self._inputs)
        for d in defs:
            chip = self.chips.get(d.id)
            if chip is None:
                chip = MathChip(d.id)
                chip.apply_theme(self._dark)
                chip.toggle.toggled.connect(lambda on, m=d.id: self.visibility_changed.emit(m, on))
                chip.menu_button.clicked.connect(lambda _=False, m=d.id: self._edit(m))
                chip.menu_button.setVisible(self._editable)
                self.chips[d.id] = chip
            self._chips_layout.addWidget(chip)   # re-adding keeps the id order
        for d in defs:
            chip = self.chips[d.id]
            reason = self._status.get(d.id)
            unit = "" if reason is not None else (mc.result_unit(d, unit_of) or "")
            full_text = f"{d.id}  {mc.display_name(d, name_of)}  {unit}".rstrip()
            _fit_chip_toggle(chip.toggle, full_text)
            chip.toggle.setEnabled(reason is None)
            chip.toggle.setToolTip(reason if reason is not None
                                   else f"{full_text}\nShow or hide {d.id}")
            chip.toggle.blockSignals(True)
            chip.toggle.setChecked(self._visible.get(d.id, True))
            chip.toggle.blockSignals(False)
        self._refresh_add()

    def set_editable(self, editable: bool) -> None:
        self._editable = bool(editable)
        for chip in self.chips.values():
            chip.menu_button.setVisible(self._editable)
        self.setVisible(self._editable)             # a read-only view has no math controls at all
        self._refresh_add()

    def apply_theme(self, dark: bool) -> None:
        self._dark = bool(dark)
        for chip in self.chips.values():
            chip.apply_theme(self._dark)
        self._style_add()

    def _style_add(self) -> None:
        from .plot import _check_button_style
        self.add_button.setStyleSheet(_check_button_style(self._dark, colours.CAPTURE_FILL,
                                                          colours.muted(self._dark)))

    def _refresh_add(self) -> None:
        self.add_button.setVisible(self._editable)
        full = mc.next_free_id(mc.parse_defs(self._math)) is None or len(self._math) >= mc.MAX_MATH
        if full:
            self.add_button.setEnabled(False)
            self.add_button.setToolTip("Up to four math channels")
        elif not self._inputs:
            self.add_button.setEnabled(False)
            self.add_button.setToolTip("Needs a capture to take inputs from")
        else:
            self.add_button.setEnabled(True)
            self.add_button.setToolTip("Add a math channel (a function of the channels)")

    # ---- editing -------------------------------------------------------------------------------
    def _add(self) -> None:
        mid = mc.next_free_id(mc.parse_defs(self._math))
        if mid is None:
            return
        traces = {ch: _UnitOnly(unit) for ch, (_, unit) in self._inputs.items()}
        d = mc.default_def(mid, traces)           # type: ignore[arg-type]
        out = [copy.deepcopy(m) for m in self._math]
        out.append(mc.to_json([d])[0])
        out.sort(key=lambda m: str(m.get("id", "")) if isinstance(m, dict) else "")
        self.changed.emit(out)

    def _edit(self, mid: str) -> None:
        cur = next((m for m in self._math if isinstance(m, dict) and m.get("id") == mid), None)
        if cur is not None:
            self._open(mid, cur, new=False)

    def _open(self, mid: str, current: dict, new: bool) -> None:
        self.edit_started.emit()
        ed = self.make_editor(mid, current, copy.deepcopy(self._math),
                              dict(self._inputs), self)
        ed.setModal(True)
        ed.accepted.connect(lambda: self._done(ed, mid))
        ed.rejected.connect(self.edit_rejected.emit)
        ed.finished.connect(lambda _=0: ed.deleteLater())
        ed.open()

    def _done(self, ed: MathEditor, mid: str) -> None:
        res = ed.result()
        out = [copy.deepcopy(m) for m in self._math]
        idx = next((i for i, m in enumerate(out) if isinstance(m, dict) and m.get("id") == mid), None)
        if res is None:
            if idx is None:
                self.edit_rejected.emit()     # the id is already gone: free the edit anchor, write nothing
                return
            del out[idx]
        elif idx is None:
            out.append(res)
            out.sort(key=lambda m: str(m.get("id", "")) if isinstance(m, dict) else "")
        else:
            out[idx] = res
        self.changed.emit(out)


class _UnitOnly:
    """What `default_def` needs of a trace: its unit."""

    def __init__(self, unit: str) -> None:
        self.unit = unit


_CHIP_MAX_W = 240
_CHIP_CHROME = 16


def _fit_chip_toggle(btn: _ChipToggle, full_text: str) -> None:
    """Size a math chip's toggle from bold font metrics, eliding in the middle above _CHIP_MAX_W."""
    base = btn.font()
    max_w = 0
    for weight in (QFont.Weight.DemiBold, QFont.Weight.Bold):
        bf = QFont(base)
        bf.setWeight(weight)
        max_w = max(max_w, QFontMetrics(bf).horizontalAdvance(full_text))
    cap = _CHIP_MAX_W - _CHIP_CHROME
    if max_w > cap:
        bf = QFont(base)
        bf.setWeight(QFont.Weight.Bold)
        shown = QFontMetrics(bf).elidedText(full_text, Qt.ElideMiddle, cap)
        btn._preferred_w = _CHIP_MAX_W
    else:
        shown = full_text
        btn._preferred_w = max(56, max_w + _CHIP_CHROME)
    btn.setText(shown)
    btn.updateGeometry()
