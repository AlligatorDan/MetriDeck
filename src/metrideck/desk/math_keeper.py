"""What a device page does with its math channels: keep the setup for the device, save it with every capture
the page takes, and rewrite the capture the page is showing when the person edits the math.

Math is only ever definitions and arithmetic on a capture already in memory. Nothing here asks an instrument
for anything (a Fluke 199C stops a TrendPlot recording on any query)."""
from __future__ import annotations

import copy
from typing import Callable

from PySide6.QtWidgets import QMessageBox, QWidget

from ..records.analyses import refresh_math_entries
from ..config import DeviceMath
from ..records.library import MathChangedError, reload as reload_record, sidecar_absent
from .plot import WaveformView
from ..quantities import short_channel_label


def ask_remove(parent: QWidget | None, text: str) -> bool:
    answer = QMessageBox.question(parent, "Remove math channel", text,
                                  QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
    return answer == QMessageBox.Yes


def confirm_removal(old: list, new: list, stored_on: Callable[[str], int],
                    confirm: Callable[[str], bool]) -> bool:
    """False when an id in `old` is missing from `new`, analyses are stored on it and the person says No."""
    gone = sorted({d.get("id") for d in old if isinstance(d, dict)} -
                  {d.get("id") for d in new if isinstance(d, dict)})
    for mid in gone:
        n = stored_on(mid)
        if n and not confirm(f"Remove {mid}? {n} stored analyses on {mid} in this capture will be removed too."):
            return False
    return True


def stored_count(rec, mid: str) -> int:
    """Stored analyses on `mid` in `rec`'s sidecar, read now (not as the caller last saw it)."""
    if rec is None:
        return 0
    try:
        entries = reload_record(rec).analyses
    except Exception:  # noqa: BLE001
        entries = rec.analyses
    return sum(1 for e in entries if isinstance(e, dict) and e.get("channel") == mid)


class MathKeeper:
    """One page's math: `view` is its WaveformView, `device_id` the key in the desk config.

    An edit rewrites only the capture the page is showing. If that capture's own save is still running, the
    edit waits for that save (and no other): it is held against the save task, not the page."""

    def __init__(self, parent: QWidget, device_id: str, view: WaveformView, library,
                 device_math: DeviceMath | None, report: Callable[[str], None],
                 on_rewritten: Callable[[object], None] | None = None) -> None:
        self.device_id = device_id
        self.view = view
        self.library = library
        self._device_math = device_math
        self._local: list[dict] = []            # a page built without a desk config keeps its math in memory
        self._report = report                   # a failed rewrite: said in the page's own status line
        self._on_rewritten = on_rewritten
        self.confirm: Callable[[str], bool] = lambda text: ask_remove(parent, text)
        self.record = None                      # the saved record of the capture shown (None: not saved)
        self.capture = None                     # the capture shown, in memory (a live frame included)
        self._conflicted = None                 # the record whose math changed elsewhere (Analyse): the page
                                                # stops rewriting it until the page shows another capture (C1)
        self._baseline: list[dict] | None = None  # the keeper's own deep copy of the math it believes the shown
                                                # record's sidecar holds: no other holder of the record object can
                                                # move it (final review round 3, R-A9)
        self._shown_task = None                 # the save that is writing the shown capture's record
        self._tasks: list = []                  # saves in flight, oldest first
        self._pending: dict = {}                # save task -> the newest edit waiting for its record
        view.set_math(self.setup())
        self._last = view.math()
        view.math_changed.connect(self._on_changed)

    # ---- the device's setup --------------------------------------------------------------------------
    def setup(self) -> list[dict]:
        if self._device_math is None:
            return copy.deepcopy(self._local)
        return self._device_math.get(self.device_id)

    def _store(self, math: list[dict]) -> None:
        if self._device_math is None:
            self._local = copy.deepcopy(list(math))
        else:
            self._device_math.set(self.device_id, math)

    # ---- the keeper's own baseline -------------------------------------------------------------------
    def _baseline_of(self, rec) -> list[dict]:
        """What the keeper believes `rec`'s sidecar holds: nothing when the sidecar is confirmed absent
        (a save whose metadata write warned left math the disk never held; a deleted sidecar holds
        nothing), else a deep copy of the record's math - taken at this moment (final review round 3,
        R-A9). The copy is the keeper's own: no other holder of the record object can move it."""
        return [] if sidecar_absent(rec) else copy.deepcopy(rec.math)

    # ---- what the page shows and saves ---------------------------------------------------------------
    def begin(self, task, capture) -> None:
        """A save of `capture` has started. If that capture is the one shown, it is the one an edit waits for."""
        self._tasks.append(task)
        if self.capture is capture and self.record is None:
            self._shown_task = task

    def show(self, capture, record=None) -> None:
        """The page now shows `capture`: a saved record's, or (no record) a live frame / an unsaved capture."""
        if capture is not self.capture:
            self._shown_task = None             # another capture on show: an edit no longer waits for that save
        self.capture, self.record = capture, record
        self._conflicted = None                 # another capture on show: its math is written again as before
        self._baseline = None if record is None else self._baseline_of(record)
        if record is not None:
            self._shown_task = None

    def forget(self) -> None:
        self.capture = self.record = self._shown_task = None
        self._conflicted = None
        self._baseline = None

    def saved(self, task, record, capture, shown: bool) -> None:
        """A save finished. `shown`: the page now shows this capture because of it; a frame that was already
        on show (a saved Live frame) is shown too. A shown record ends with the device's current setup. A
        record no longer shown still gets the edit that was made while it was (held against its save)."""
        if task in self._tasks:
            self._tasks.remove(task)
        pending = self._pending.pop(task, None)
        displayed = shown or capture is self.capture
        if displayed:
            if shown:
                self.show(capture, record)
            elif record is not None:
                self.record, self._shown_task = record, None
                self._baseline = self._baseline_of(record)   # the save's record becomes the shown one
        if record is None:
            return
        target = self._last if displayed else pending
        if target is not None and record.math != target:
            # The expected list: the keeper's own baseline for the shown record; for a held edit no
            # longer shown, computed from the record itself, at this moment (R-A9).
            expected = self._baseline if displayed else self._baseline_of(record)
            self._rewrite(target, record, capture, expected)

    # ---- an edit through the math bar ----------------------------------------------------------------
    def _on_changed(self, new: list) -> None:
        new = copy.deepcopy(list(new))
        old = self._last
        cap, rec = self.capture, self.record       # the capture the question is raised for
        # the question's counts belong to the capture it was raised for, not to whatever shows when it lands
        if not confirm_removal(old, new, lambda mid: stored_count(rec, mid), self.confirm):
            if self.capture is cap and self.record is rec:
                self.view.set_math(old)            # does not emit: nothing is written, the setup is unchanged
            # the shown capture changed while the question was open: the answer belongs to the capture it
            # was asked for; the view now shows another capture's math and is left as it is
            return
        if self.capture is not cap or self.record is not rec:
            return                                 # the capture changed while the question was open: an
            # approved removal may target only the capture it was raised for, which the page no longer
            # shows - the stale edit is dropped and the shown capture is left as it is
        self._last = new
        self._store(new)
        if self.record is not None:
            if self.record is not self._conflicted:    # its math changed elsewhere: the page leaves it alone
                self._rewrite(new, self.record, self.capture, self._baseline)
        elif self._shown_task is not None:
            self._pending[self._shown_task] = new

    def _rewrite(self, math: list[dict], rec, cap, expected: list[dict]) -> None:
        try:
            name_of = lambda ch: short_channel_label(ch, rec.settings)
            fresh = self.library.set_math(rec, math,
                                          expected_math=expected,
                                          refresh=lambda entries: refresh_math_entries(entries, math, cap,
                                                                                       name_of=name_of))
        except MathChangedError:
            # The capture's math changed in Analyse (or elsewhere) after the page last saw it: the
            # rewrite is refused, and the page stops rewriting this capture until it shows another
            # (final review C1). The device's setup still changed; nothing is written over the disk.
            self._conflicted = rec
            self._report(f"Math not saved to {rec.name}: its math was changed in Analyse. Edit it there.")
            return
        except Exception as e:  # noqa: BLE001 - the page says so and keeps the device's setup
            self._report(f"Math not saved to {rec.name}: {e}")
            return
        if rec is self.record:
            self._baseline = copy.deepcopy(fresh.math)   # R-A9: the keeper's own baseline advances with its write
        if self._on_rewritten is not None:
            self._on_rewritten(fresh)
