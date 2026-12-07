"""What a device page does with its math channels: keep the setup for the device, save it with every capture
the page takes, and rewrite the capture the page is showing when the person edits the math.

Math is only ever definitions and arithmetic on a capture already in memory. Nothing here asks an instrument
for anything (a Fluke 199C stops a TrendPlot recording on any query)."""
from __future__ import annotations

import copy
from typing import Callable

from PySide6.QtWidgets import QMessageBox, QWidget

from .analyses import refresh_math_entries
from .config import DeviceMath
from .plot import WaveformView


def _ask_remove(parent: QWidget | None, text: str) -> bool:
    answer = QMessageBox.question(parent, "Remove math channel", text,
                                  QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
    return answer == QMessageBox.Yes


class MathKeeper:
    """One page's math: `view` is its WaveformView, `device_id` the key in the desk config."""

    def __init__(self, parent: QWidget, device_id: str, view: WaveformView, library,
                 device_math: DeviceMath | None, report: Callable[[str], None],
                 saving: Callable[[], bool]) -> None:
        self.device_id = device_id
        self.view = view
        self.library = library
        self._device_math = device_math
        self._local: list[dict] = []            # a page built without a desk config keeps its math in memory
        self._report = report                   # a failed rewrite: said in the page's own status line
        self._saving = saving                   # whether any save from this page is still running
        self._parent = parent
        self.confirm: Callable[[str], bool] = lambda text: _ask_remove(parent, text)
        self.record = None                      # the saved record this page is showing (None: a live frame)
        self.capture = None                     # ... and its capture, in memory
        self._pending: list[dict] | None = None     # the newest edit, waiting for a record still being saved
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

    def current(self) -> list[dict]:
        """What a capture saved now carries."""
        return self.view.math()

    def shown_math(self) -> list[dict]:
        """The math of what this page shows: its saved record's own, else the device's setup."""
        if self.record is not None:
            return copy.deepcopy(list(self.record.math))
        return self.current()

    # ---- what the page shows -------------------------------------------------------------------------
    def show(self, record, capture) -> None:
        self.record, self.capture = record, capture

    def forget(self) -> None:
        """The page shows something with no file (a live frame): there is nothing to rewrite."""
        self.record = self.capture = None

    def saved(self, record, capture, shown: bool) -> None:
        """A save from this page finished. A record that is now shown takes an edit made while it was saving."""
        if shown:
            self.show(record, capture)          # a capture whose save failed has no file to rewrite
        if self._pending is None:
            return
        math = self._pending
        if not self._saving():
            self._pending = None                # the last save in flight: nothing more is waiting
        if record is not None and shown and record.math != math:
            self._rewrite(math)

    # ---- an edit through the math bar ----------------------------------------------------------------
    def _on_changed(self, new: list) -> None:
        new = copy.deepcopy(list(new))
        old = self._last
        gone = sorted({d.get("id") for d in old if isinstance(d, dict)} -
                      {d.get("id") for d in new if isinstance(d, dict)})
        for mid in gone:
            n = self._stored_on(mid)
            if n and not self.confirm(f"Remove {mid}? {n} stored analyses on {mid} in this capture "
                                      "will be removed too."):
                self.view.set_math(old)         # does not emit: nothing is written, the setup is unchanged
                return
        self._last = new
        self._store(new)
        if self.record is not None:
            self._rewrite(new)
        if self._saving():
            self._pending = new

    def _stored_on(self, mid: str) -> int:
        if self.record is None:
            return 0
        return sum(1 for e in self.record.analyses if isinstance(e, dict) and e.get("channel") == mid)

    def _rewrite(self, math: list[dict]) -> None:
        rec = self.record
        try:
            analyses = refresh_math_entries(rec.analyses, math, self.capture)
            self.library.set_math(rec, math, analyses)
        except Exception as e:  # noqa: BLE001 - the page says so and keeps the device's setup
            self._report(f"Math not saved to {rec.name}: {e}")
