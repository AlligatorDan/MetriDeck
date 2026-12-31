"""The "All instruments" page: one compact lane per instrument, and one Capture all button.

The lanes are a second view of the same panels the instrument list switches between: each shows what the
service reports about its instrument, the settings and the latest capture its own panel already has, and
clicking its name switches to that panel. Nothing here opens an instrument or waits for one: a Capture all
asks every capturable panel in parallel for its own capture, and waits on
`bench_capture_done(tag, record, reason)` - the one answer every request always gives, whether it was
captured, refused, cancelled or never started.

`BENCH_WAIT_S` is how long one instrument is willing to *wait for a lock* another program holds before it
is given up on. It is not a time limit on a capture: once an instrument is answering, however long its
transfer takes, the Capture all waits for it.
"""
from __future__ import annotations

import copy
import uuid
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget

from ..instruments.models import MODELS, get_model
from ..instruments.registry import HANTEK, InstrumentConfig
from .. import colours
from .capture_tab import capture_style
from ..records.library import capture_fingerprint
from .plot import WaveformView
from .status import StatusView, instrument_view, view
from .supplies_page import is_supply

BENCH_WAIT_S = 5.0                  # at most this long waiting for an instrument someone else is using
CAPTURE_ALL = "Capture all"
CAPTURING = "Capturing…"
NOT_READ = "settings not read"
CANCELLED = "cancelled"


def display_name(ident: str, config: InstrumentConfig | None) -> str:
    """What an instrument is called in a sentence and on its lane: "Fluke 123"."""
    if ident == HANTEK.id:
        return MODELS[HANTEK.model].display_name
    if config is None:
        return ident
    desc = get_model(config.model)
    return desc.display_name if desc is not None else config.model


class _Dot(QLabel):
    """The lane's status dot, in the colours the status bar and the instrument list use."""

    def __init__(self) -> None:
        super().__init__()
        self.color = "green"
        self.setFixedSize(14, 14)
        self.setAccessibleName("status")

    def show_view(self, shown: StatusView, dark: bool) -> None:
        self.color = shown.color
        self.setToolTip(shown.text)
        self.setStyleSheet(f"background: {colours.trace(shown.color, dark)}; border-radius: 7px;")


class Lane(QFrame):
    """One instrument: its name (click it to go to its panel), status, key settings and last capture."""

    selected = Signal(str)              # its name was clicked: show this instrument

    def __init__(self, ident: str, title: str, dark: bool) -> None:
        super().__init__()
        self.setObjectName("benchLaneCard")
        self.setFrameShape(QFrame.NoFrame)
        self.ident = ident
        self._dark = dark
        self.shown: object = None       # the capture its plot is showing, so it is never drawn twice
        self._shown_meta: tuple | None = None
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Expanding)

        self.name = QPushButton(title)
        self.name.setFlat(True)
        self.name.setCursor(Qt.PointingHandCursor)
        self.name.setToolTip(f"Show {title}")
        self.state = _Dot()
        self.status = QLabel("")
        self.settings_label = QLabel(NOT_READ)
        self.outcome = QLabel("")
        self.outcome.hide()
        self.plot = WaveformView(compact=True)
        self.plot.set_empty_text("no capture yet")
        self.plot.set_math_editable(False)      # a lane is compact: math is edited on the instrument's own page

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)
        top.addWidget(self.state)
        top.addWidget(self.name)
        top.addWidget(self.status)
        top.addStretch(1)
        body = QVBoxLayout(self)
        body.setContentsMargins(10, 6, 10, 6)
        body.setSpacing(2)
        body.addLayout(top)
        body.addWidget(self.settings_label)
        body.addWidget(self.outcome)
        body.addWidget(self.plot, 1)
        self.name.clicked.connect(lambda: self.selected.emit(self.ident))
        self.apply_theme(dark)

    def set_title(self, title: str) -> None:
        self.name.setText(title)
        self.name.setToolTip(f"Show {title}")

    def set_status(self, shown: StatusView, dark: bool) -> None:
        self._dark = dark
        self.state.show_view(shown, dark)
        self.status.setText("" if shown.color == "green" else shown.text)
        self.status.setStyleSheet(f"color: {colours.trace(shown.color, dark)};")

    def set_settings(self, text: str) -> None:
        self.settings_label.setText(text or NOT_READ)

    def show_capture(self, cap: object, *, name: str | None = None, settings: dict | None = None,
                     math: list[dict] | None = None) -> None:
        """Its latest capture, as its own panel has it in memory: never read back off the disk here. `math` is
        that capture's own math list (the device's setup when it has no record yet); the lane only shows it."""
        if cap is None:
            if self.shown is not None or self._shown_meta is not None or self.plot.curves or self.plot.bands:
                self.shown = None
                self._shown_meta = None
                self.plot.clear()
                self.plot.set_info()
                self.plot.set_math([])
            return
        math = copy.deepcopy(list(math)) if math else []
        meta = (name, dict(settings) if settings is not None else None, math)
        if cap is self.shown and meta == self._shown_meta:
            return
        self.shown = cap
        self._shown_meta = meta
        self.plot.set_math(math)
        self.plot.set_capture_info(name, cap, settings)
        self.plot.show_capture(cap)

    def say(self, text: str, colour: str | None) -> None:
        self.outcome.setText(text)
        self.outcome.setVisible(bool(text))
        self.outcome.setStyleSheet("" if colour is None else f"color: {colours.trace(colour, self._dark)};")

    def apply_theme(self, dark: bool) -> None:
        self._dark = dark
        bg = "#232730" if dark else "#ffffff"
        border = "#323744" if dark else "#cfd5df"
        fg = "#e6e9ef" if dark else "#181c24"
        self.setStyleSheet(
            f"#benchLaneCard {{ background-color: {bg}; border: 1px solid {border}; border-radius: 7px; }}"
        )
        self.name.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; padding: 1px 2px; "
            f"font-weight: 600; font-size: 10.5pt; color: {fg}; }}"
            f"QPushButton:hover {{ text-decoration: underline; }}"
        )
        self.settings_label.setStyleSheet(f"color: {colours.muted(dark)};")
        self.plot.apply_theme(dark)


class BenchView(QWidget):
    """Every instrument at once, and one Capture all button that captures every instrument in parallel."""

    message = Signal(str)
    selected = Signal(str)              # a lane's name was clicked: show that instrument
    group_finished = Signal(object)     # the manifest was written for the finished Capture all

    def __init__(self, library, panels: dict[str, object], parent: QWidget | None = None, *,
                 meter_panels: dict[str, object] | None = None) -> None:
        super().__init__(parent)
        self.library = library
        self.panels = panels            # scope panels on Waveforms (live dict)
        self._meter_panels: dict[str, object] = meter_panels if meter_panels is not None else {}
        self.lanes: dict[str, Lane] = {}
        self.group: dict | None = None      # the Capture all being taken, or the last one taken
        self.manifest: dict | None = None   # its outcome, as written; None until every one has answered
        self._configs: dict[str, InstrumentConfig] = {}
        self._lane_panels: dict[str, object] = {}
        self._names: dict[str, str] = {}          # instrument -> what it was called when the run started
        self._views: dict[str, StatusView] = {}
        self._me_pid = 0
        self._dark = True
        self._seq: list[str] = []           # who has not been asked yet
        self._outstanding: dict[str, object] = {}   # asked and not answered yet: instrument -> its tag
        self._asked: dict[str, object] = {}         # instrument -> the panel it was asked by, while it owes
        self._captured: dict[str, str] = {}         # instrument -> the file its record went to
        self._captured_fp: dict[str, str | None] = {}     # instrument -> that record's fingerprint (its identity)
        self._skipped: dict[str, str] = {}          # instrument -> why it was not captured
        self._warnings: dict[str, str] = {}         # instrument -> warning on a saved capture (e.g. sidecar)
        self._run_dir: Path | None = None           # starting captures folder, pinned for the run
        self._watched: list[object] = []            # panels whose `bench_capture_done` we listen to
        self._aborted = self._advancing = self._finished = False

        self.capture_button = QPushButton(CAPTURE_ALL)
        self.capture_button.setMinimumWidth(130)
        self.capture_button.setStyleSheet(capture_style(self._dark))
        self.capture_button.setToolTip(
            "Capture every instrument in parallel. An instrument another program is using "
            f"is waited for for {BENCH_WAIT_S:g} s and then skipped.")
        self.note = QLabel("")
        self.note.setWordWrap(True)
        self._scroll = QScrollArea()
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._lane_box = QWidget()
        self._lane_layout = QVBoxLayout(self._lane_box)
        self._lane_layout.setContentsMargins(0, 0, 4, 0)
        self._lane_layout.setSpacing(8)
        self._scroll.setWidget(self._lane_box)
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(10)
        header.addWidget(self.capture_button)
        header.addWidget(self.note, 1)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(6)
        layout.addLayout(header)
        layout.addWidget(self._scroll, 1)
        self.capture_button.clicked.connect(self.capture)

    # ---- what the page tells us ---------------------------------------------------------------------
    def set_meter_panels(self, meter_panels: dict[str, object] | None) -> None:
        """Bind the live panels of the other tabs (Meters, Supplies & Loads)."""
        self._meter_panels = meter_panels if meter_panels is not None else {}

    def _all_panels(self) -> dict[str, object]:
        """Combined live panel mapping across Waveforms (scopes) and the other tabs."""
        if not self._meter_panels:
            return self.panels
        merged = dict(self._meter_panels)
        merged.update(self.panels)
        return merged

    @staticmethod
    def _sync_lane(lane: Lane, panel: object) -> None:
        if panel is None:
            lane.set_settings("")
            lane.show_capture(None)
            return
        lane.set_settings(getattr(panel, "bench_summary", lambda: NOT_READ)())
        lane.show_capture(
            getattr(panel, "last_capture", None),
            name=getattr(panel, "last_capture_name", None),
            settings=getattr(panel, "last_capture_settings", None),
            math=getattr(panel, "last_capture_math", None),
        )

    def set_instruments(self, items: list[InstrumentConfig]) -> None:
        """One lane per instrument, in the order of the instrument list: the Hantek first, then the meters."""
        wanted = [HANTEK] + [config for config in items if config.id != HANTEK.id]
        old_configs = dict(self._configs)
        self._configs = {config.id: config for config in wanted}
        for ident in [gone for gone in self.lanes if gone not in self._configs]:
            lane = self.lanes.pop(ident)
            self._lane_panels.pop(ident, None)
            self._lane_layout.removeWidget(lane)
            lane.hide()
            lane.deleteLater()
        all_panels = self._all_panels()
        for position, config in enumerate(wanted):
            lane = self.lanes.get(config.id)
            desc = get_model(config.model)
            if lane is None:
                lane = Lane(config.id, display_name(config.id, config), self._dark)
                if config.id != HANTEK.id and desc is not None:
                    if desc.channels:
                        lane.plot.set_channel_names({n: letter for n, letter in enumerate(desc.channels, start=1)})
                    if not desc.captures:
                        lane.plot.set_empty_text(
                            "Open it in the Supplies & Loads tab for its controls and readouts"
                            if is_supply(config.model) else
                            "Scalar meter — open in Meters tab for live readout, sweeps & batches")
                lane.selected.connect(self.selected)
                self.lanes[config.id] = lane
                self._lane_layout.insertWidget(position, lane, 1)
            else:
                lane.set_title(display_name(config.id, config))
            panel = all_panels.get(config.id)
            prev_panel = self._lane_panels.get(config.id)
            if panel is not prev_panel or old_configs.get(config.id) != config:
                lane.say("", None)
                self._sync_lane(lane, panel)
            self._lane_panels[config.id] = panel
        # a panel that has left the bench is dropped here, so the bench is never what keeps a removed
        # instrument's page alive: the connection belongs to the panel itself, so a result that arrives while
        # it is still closing (the page parks those) reaches the run it was asked by all the same
        self._watched = [watched for watched in self._watched
                         if any(watched is live for live in all_panels.values())]
        for ident, panel in all_panels.items():
            answer = getattr(panel, "bench_capture_done", None)
            if answer is None or any(watched is panel for watched in self._watched):
                continue
            # the one answer this panel owes a Capture all, whatever else it reports along the way
            self._watched.append(panel)
            answer.connect(lambda *response, ident=ident: self._on_done(ident, *response))
        self._paint()

    def set_status(self, status: dict | None, me_pid: int) -> None:
        """The dots and words the service reports for each instrument."""
        self._me_pid = me_pid
        self._views = {HANTEK.id: view(status, me_pid)}
        instruments = (status or {}).get("instruments") or {}
        for ident in self.lanes:
            if ident != HANTEK.id:
                self._views[ident] = instrument_view(instruments.get(ident), me_pid)
        self._paint()

    def refresh(self) -> None:
        """What each panel shows now: its key settings, and the capture it last took."""
        all_panels = self._all_panels()
        for ident, lane in self.lanes.items():
            self._sync_lane(lane, all_panels.get(ident))

    def apply_theme(self, dark: bool) -> None:
        self._dark = dark
        self.capture_button.setStyleSheet(capture_style(dark))
        for lane in self.lanes.values():
            lane.apply_theme(dark)
        self._paint()

    # ---- Capture all --------------------------------------------------------------------------------
    def capture(self) -> None:
        """The button. Starts a capture on every capturable instrument in parallel and returns at once:
        the rest happens asynchronously as each panel answers."""
        if self.running() or not self.lanes:
            return
        self.group = {"id": uuid.uuid4().hex,
                      "started": datetime.now().astimezone().isoformat(timespec="seconds"),
                      "instruments": list(self.lanes)}
        # what each instrument was called when the run started: one may be removed before it ends
        self._names = {ident: display_name(ident, self._configs.get(ident))
                       for ident in self.group["instruments"]}
        self.manifest = None
        self._captured, self._captured_fp, self._skipped, self._warnings = {}, {}, {}, {}
        self._run_dir = Path(self.library.dir)
        self._seq, self._outstanding, self._asked = list(self.group["instruments"]), {}, {}
        self._aborted = self._advancing = self._finished = False
        for lane in self.lanes.values():
            lane.say("", None)
        self._paint()
        self._advance()

    def running(self) -> bool:
        """A Capture all whose instruments have not all been answered yet. One instrument being captured is
        not the run being over: it stays running, and its button stays locked, until the last answer lands."""
        return self.group is not None and not self._finished

    def abort(self) -> None:
        """The window is closing: nothing more of a Capture all is to be asked or started. Every instrument
        the run never reached is answered for now, as a skip like any other. What an instrument still owes
        is *not* answered here: its worker has not been stopped yet and a capture may already be on its way
        to its panel, which is the one that answers for itself. `shutdown` answers for anything left over,
        once the workers have stopped and the results that were already sent have been delivered."""
        if not self.running():
            return
        self._aborted = True
        for ident in self._seq:                     # never even asked: that is a skip like any other
            self._skipped[ident] = CANCELLED
            lane = self.lanes.get(ident)
            if lane is not None:
                lane.say(CANCELLED, "amber")
        self._seq = []
        self._advance()

    def instrument_leaving(self, ident: str) -> None:
        """One instrument is being taken out of the bench during a run: nothing more may be asked of it, and
        what it still owes is answered by `instrument_closing` once its worker has stopped."""
        if ident in self._seq:
            self._seq.remove(ident)
            self._skipped[ident] = CANCELLED
            lane = self.lanes.get(ident)
            if lane is not None:
                lane.say(CANCELLED, "amber")

    def instrument_closing(self, ident: str) -> None:
        """Its worker has stopped and its results already on their way have been delivered: whatever it still
        owes is answered now, unless its record is on its way to the library, in which case that answer still
        counts, because a record that is in the library belongs in the note for the run."""
        tag = self._outstanding.get(ident)
        if tag is not None and self._saving(ident) != tag:
            self._resolve(ident, tag, None, CANCELLED)
        self._advance()

    def shutdown(self) -> None:
        """The page is closing: its instrument threads have stopped, their results already on their way have
        been delivered and every panel has been left to answer for itself, so nothing may be left owing an
        answer. A record its panel is still writing answers for itself, when it lands."""
        self.abort()
        for ident, tag in list(self._outstanding.items()):
            if self._saving(ident) != tag:
                self._resolve(ident, tag, None, CANCELLED)
        self._advance()

    def _panel(self, ident: str) -> object:
        """The panel this run asked `ident` through: the live one while it is on the bench, and the one that
        was taken out of it while it still owes an answer, so a parked panel can still be asked whether it is
        writing a record."""
        return self._asked.get(ident) or self._all_panels().get(ident)

    def _saving(self, ident: str) -> object:
        """The tag whose record this instrument's panel is still writing (None: it is capturing, not saving)."""
        panel = self._panel(ident)
        return None if panel is None else getattr(panel, "bench_saving", lambda: None)()

    def _advance(self) -> None:
        """Launch every instrument waiting in `self._seq` in parallel, and finish once all outstanding
        requests have answered."""
        if self._advancing:
            return
        self._advancing = True
        try:
            while self._seq and not self._aborted:
                ident = self._seq.pop(0)
                tag = (str(self.group["id"]), ident)
                cfg = self._configs.get(ident)
                desc = get_model(cfg.model) if cfg is not None else None
                if desc is not None and not desc.captures:
                    self._resolve(ident, tag, None, "scalar meter (no waveform capture)")
                    continue
                panel = self._all_panels().get(ident)
                ask = getattr(panel, "request_bench_capture", None) if panel is not None else None
                if ask is None:
                    self._resolve(ident, tag, None, "this instrument cannot be captured")
                    continue
                self._outstanding[ident], self._asked[ident] = tag, panel
                ask(tag, self.group, captures_dir=self._run_dir)
        finally:
            self._advancing = False
        if self.group is not None and not self._finished and not self._seq and not self._outstanding:
            self._finish()

    def _on_done(self, ident: str, tag: object, record: object, reason: str | None) -> None:
        """The panel's one answer to one request. Anything else that comes for the same request is ignored:
        the bench counts each instrument once, however many ways the panel also has of reporting."""
        if self.group is None or self._outstanding.get(ident) != tag:
            return
        self._resolve(ident, tag, record, reason)
        self._advance()

    def _resolve(self, ident: str, tag: object, record: object, reason: str | None) -> None:
        self._outstanding.pop(ident, None)
        panel = self._asked.pop(ident, None)    # this request is answered: its panel no longer owes one
        self._abandon(panel, tag)
        lane = self.lanes.get(ident)
        live_panel = self._all_panels().get(ident)
        paint_lane = lane is not None and (panel is live_panel or panel is None)
        if record is not None:
            self._captured[ident] = str(record.npz.name)
            # None = identity expected but unknown (the read failed): the listing then matches it to nothing
            self._captured_fp[ident] = capture_fingerprint(record.npz, record.created)
            warning = reason or getattr(record, "warning", None)
            if warning:
                self._warnings[ident] = str(warning)
            if paint_lane:
                lane.show_capture(
                    getattr(live_panel, "last_capture", None),
                    name=getattr(live_panel, "last_capture_name", None) or getattr(record, "name", None),
                    settings=getattr(live_panel, "last_capture_settings", None) or getattr(record, "settings", None),
                    math=getattr(live_panel, "last_capture_math", None) or getattr(record, "math", None),
                )
                if warning:
                    lane.say(f"captured {getattr(record, 'created_label', '')} ({warning})", "amber")
                else:
                    lane.say(f"captured {getattr(record, 'created_label', '')}", "green")
        else:
            self._skipped[ident] = reason or "not captured"
            if paint_lane:
                lane.say(self._skipped[ident], "amber")

    def _abandon(self, panel: object, tag: object) -> None:
        """Tell the panel this request is answered. A capture that turns up afterwards - one its worker had
        already sent, too late for the note - is then an ordinary capture, never a record filed under a run
        that has written that this instrument was skipped."""
        give_up = getattr(panel, "bench_capture_abandoned", None) if panel is not None else None
        if give_up is not None:
            give_up(tag)

    def _finish(self) -> None:
        """Every instrument of this run has been answered: write its note, once, and say what happened."""
        self._finished = True
        self._asked = {}                        # the run holds no panel any more
        self.manifest = dict(self.group, finished=datetime.now().astimezone().isoformat(timespec="seconds"),
                             captured=dict(self._captured), captured_fp=dict(self._captured_fp),
                             skipped=dict(self._skipped))
        if self._warnings:
            self.manifest["warnings"] = dict(self._warnings)
        wrote = False
        try:
            self.library.write_group_manifest(self.manifest, captures_dir=self._run_dir)
            wrote = True
        except OSError as e:
            self.message.emit(f"Could not write the note for this Capture all: {e}")
        self._run_dir = None
        if wrote:
            self.group_finished.emit(self.manifest)
        self._paint()
        self.message.emit(self._summary())

    def _summary(self) -> str:
        """The run in one line: what was captured, and why anything was not."""
        order = self.group["instruments"]
        names = self._names
        got = [names[ident] for ident in order if ident in self._captured]
        missed = [f"{names[ident]}: {self._skipped[ident]}" for ident in order if ident in self._skipped]
        warned = [f"{names[ident]}: {self._warnings[ident]}" for ident in order if ident in self._warnings]
        line = f"Captured {', '.join(got)}" if got else "Captured nothing"
        if missed:
            line += ("; skipped " if got else "; ") + "; ".join(missed)
        if warned:
            line += "; warning: " + "; ".join(warned)
        return line

    # ---- painting -----------------------------------------------------------------------------------
    def _paint(self) -> None:
        busy = self.running()
        self.capture_button.setEnabled(not busy)
        self.capture_button.setText(CAPTURING if busy else CAPTURE_ALL)
        for ident, lane in self.lanes.items():
            shown = self._views.get(ident)
            if shown is not None:
                lane.set_status(shown, self._dark)
            if ident in self._skipped:
                lane.status.setToolTip(self._skipped[ident])
        self.note.setText("" if self.group is None or not self._finished else self._summary())
