"""Somebody wants to change a supply, a load or a board that another program controls: wait for it, or stop it.

`Busy` is the one place in the window that knows about this. It works from the status that the service publishes and from
nothing else, asks with a popup that blocks nothing, waits, and has the service stop a program (`service/stopped.py`). What
was clicked is never sent later by itself: by then the program may have left things in another state."""
from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any

from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from ..errors import StaleDecision
from ..instruments.models import get_model
from ..service.bench import BenchResult
from ..service.stopped import Stopping, allow_again, stop_program
from .. import colours
from .notice import Notice

FREE_FOR_S = 1.0        # nobody controls it for so long: then the program is done with it, and not between two steps
LOOK_S = 2.0            # so long the status may take to show what the service has just said
_WINDOW = "MetriDeck"    # what a window of this program calls itself
_WHAT_STOPPING_DOES = "Stopping it switches its supplies and loads off first, then puts its boards at their safe values."
_WHAT_IS_HAPPENING = ("Its supplies and loads go off first, then its boards go to their safe values.",
                      "If an instrument does not answer, this takes about half a minute.")
_TOO_OLD = ("The MetriDeck service that is running is older than this window and cannot stop a program. It ends by itself "
            "once no program uses it.")
_NOT_DONE = {"a check": "The check was not started", "the line": "The line was not sent",
             "the register": "The register was not written"}    # (what else would be called a change to something)
COMMAND = "the command "                                    # ... and its name


def _not_done(what: str) -> str:
    if what.startswith(COMMAND):
        return f"T{what[1:]} was not sent"
    return _NOT_DONE.get(what, f"Your change to {what} was not sent")


# ---- who has it ------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Holder:
    """The program that controls `instrument` (`title`: what the window calls it), with its session there."""

    instrument: str
    title: str
    session: str
    name: str
    pid: int

    @property
    def is_window(self) -> bool:
        return self.name == _WINDOW

    @property
    def called(self) -> str:
        return "another MetriDeck window" if self.is_window else self.name

    @property
    def called_first(self) -> str:
        """At the beginning of a sentence."""
        return "Another MetriDeck window" if self.is_window else self.name

    @property
    def stop_text(self) -> str:
        return "Stop the other window" if self.is_window else "Stop the script"

    def is_of(self, other: Holder) -> bool:
        """The same program. (One that does not say which process it is, is known by its session only.)"""
        return self.pid == other.pid if self.pid > 0 else self.session == other.session


def _instruments(status: dict | None) -> dict[str, dict]:
    return (status or {}).get("instruments") or {}


def _control(entry: dict | None) -> dict:
    """Who controls it, of a supply or load (`outputs`) or a board (`io`)."""
    entry = entry or {}
    return next((entry[key] for key in ("outputs", "io") if isinstance(entry.get(key), dict)), {})


def holder_of(status: dict | None, ident: str, me_pid: int | None = None) -> Holder | None:
    """Who controls it now. None: nobody, or this window (`me_pid`)."""
    control = _control(_instruments(status).get(ident))
    session, pid = control.get("controller"), int(control.get("controller_pid") or 0)
    if session is None or pid == me_pid:
        return None
    return Holder(ident, ident, str(session), str(control.get("controller_name") or "?"), pid)


def also_controlled(status: dict | None, holder: Holder) -> list[str]:
    """What else that program has: `["the supply spd3303x", "the board fixture"]`."""
    also = []
    for ident, entry in _instruments(status).items():
        other = holder_of(status, ident)
        if ident != holder.instrument and other is not None and holder.is_of(other):
            desc = get_model(entry.get("model"))
            kind = "board" if "io" in entry else \
                "load" if desc is not None and "electronic_load" in desc.capabilities else "supply"
            also.append(f"the {kind} {ident}")
    return also


def _listed(things: list[str]) -> str:
    return " and ".join([", ".join(things[:-1]), things[-1]] if len(things) > 1 else things)


# ---- what became of the outputs ----------------------------------------------------------------------------------
def result_text(r: BenchResult, board: bool) -> str:
    """One output after a stop or a Safe State. `board`: of an I/O board, whose safe value need not be "off"."""
    detail = f". {r.detail}" if r.detail else ""
    said = {"confirmed": "is at its safe value" if board else "is off",
            "unconfirmed": f"was told to go {'to its safe value' if board else 'off'} and cannot report itself: look at it",
            }.get(r.outcome, (f"MAY NOT BE AT ITS SAFE VALUE{detail}" if board else f"MAY STILL BE ON{detail}"))
    return f"{r.instrument} {r.channel}: {said}"


GOES_ON_TRYING = "The service goes on trying. Switch it off at the instrument if you can."


def result_colour(r: BenchResult) -> str | None:
    return {"confirmed": None, "unconfirmed": "amber"}.get(r.outcome, "red")


# ---- the popup ---------------------------------------------------------------------------------------------------
class BusyPopup(Notice):
    """`holder` has what somebody wants to change (`what`). It blocks nothing: Safe State works while it is open."""

    wait, stop, cancelled = Signal(), Signal(), Signal()

    def __init__(self, holder: Holder, also: list[str], what: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._wait, self._stop, self._cancel = QPushButton(), QPushButton(), QPushButton()
        self._wait.clicked.connect(lambda: self._say(self.wait))
        self._stop.clicked.connect(lambda: self.stop.emit())
        self._cancel.clicked.connect(self.reject)
        for button in (self._wait, self._stop, self._cancel):
            self.buttons_row.addWidget(self.quiet(button))
        self.buttons_row.insertStretch(2, 1)
        self._stop.setStyleSheet(colours.danger_button())
        self.ask(holder, also, what)

    # ---- what it shows -------------------------------------------------------------------------------------------
    def ask(self, holder: Holder, also: list[str], what: str) -> None:
        self.holder, self.what, self.stopping = holder, what, False
        self._ask(also, "")

    def ask_again(self, holder: Holder, also: list[str]) -> None:
        """Another program has it by now."""
        before, self.holder, self.stopping = self.holder, holder, False
        self._ask(also, f"{before.called_first} has let go of it. Nothing was stopped.")

    def _ask(self, also: list[str], first: str) -> None:
        h = self.holder
        self.setWindowTitle(f"{h.title} is in use")
        what = [f"It also controls {_listed(also)}."] if also else []
        what += [f"{_not_done(self.what)}."] if self.what else []
        self._show([f"{h.called_first} is using {h.title}", first, " ".join(what), _WHAT_STOPPING_DOES,
                    "After that it cannot change anything until you allow it again." if h.is_window else
                    "The script ends with an error."],
                   "Wait until it is done", h.stop_text, "Cancel")

    def show_stopping(self) -> None:
        self.stopping = True
        self._show([f"Stopping {self.holder.called}…", *_WHAT_IS_HAPPENING])

    def show_results(self, stopping: Stopping, boards: Collection[str] = ()) -> None:
        """`boards`: which of the instruments are I/O boards."""
        self.stopping = False
        results = stopping.results
        lines = [result_text(r, r.instrument in boards) for r in results] or ["It had switched nothing on."]
        if any(r.outcome == "failed" for r in results):
            lines.append(GOES_ON_TRYING)
        self._show([f"{stopping.program.name} is stopped", *lines,
                    "Nothing it sends is carried out until you allow it again."
                    + (f" {_not_done(self.what)}: click again." if self.what else "")],
                   cancel="Close", keys=[None, *map(result_colour, results)])

    def show_free(self) -> None:
        self.stopping = False
        self._show([f"{self.holder.title} is free by now", "Nothing was stopped. Click again to change it."], cancel="Close")

    def show_error(self, why: str) -> None:
        self.stopping = False
        self._show([f"{self.holder.called_first} was not stopped", why[:1].upper() + why[1:]], cancel="Cancel")

    def _show(self, lines: Iterable[str], wait: str = "", stop: str = "", cancel: str = "",
              keys: Sequence[str | None] = ()) -> None:
        for button, text in ((self._wait, wait), (self._stop, stop), (self._cancel, cancel)):
            button.setText(text)
            button.setVisible(bool(text))
        self.show_lines(lines, keys)

    def buttons(self) -> list[QPushButton]:
        """Those that are offered."""
        return [b for b in (self._wait, self._stop, self._cancel) if b.text()]

    # ---- the answers ---------------------------------------------------------------------------------------------
    def _say(self, what: Any) -> None:
        self.hide()
        what.emit()

    def reject(self) -> None:
        super().reject()
        self.cancelled.emit()


# ---- waiting and stopping ------------------------------------------------------------------------------------------
@dataclass
class _Waiting:
    holder: Holder
    timer: QTimer               # runs while nobody else controls it


class Busy(QObject):
    """One for the window. `changed`: a note (`note_of`) or the stopped programs have changed."""

    changed = Signal()
    message = Signal(str)
    _answered = Signal(object, object, object)              # from a thread: who wants it, the answer, what went wrong

    def __init__(self, parent: QWidget | None = None, *,
                 stop: Callable[[str, str, int], Stopping] = stop_program,
                 allow: Callable[[int], None] = allow_again) -> None:
        super().__init__(parent)
        self._window, self._ask_to_stop, self._ask_to_allow = parent, stop, allow
        self._status: dict | None = None
        self._me_pid = 0
        self._popups: dict[str, BusyPopup] = {}
        self._waiting: dict[str, _Waiting] = {}
        self._free: set[str] = set()                        # said to be free, and nobody has had it since
        # what the service has said, and the status does not show yet: something to do once it does, or in `LOOK_S`
        self._expected: dict[str, tuple[Callable[[Holder | None], bool], QTimer]] = {}
        self._told: Any = None
        self._over = False
        self._answered.connect(self._hand_over, Qt.QueuedConnection)

    # ---- what the tabs show --------------------------------------------------------------------------------------
    def note_of(self, ident: str) -> str:
        if ident in self._waiting:
            return f"Waiting for {self._waiting[ident].holder.called}"
        if ident not in self._free:
            return ""
        if _control(_instruments(self._status).get(ident)).get("latched"):
            return f"{ident} is free again, but locked by a Safe State: enable it again first."
        return f"{ident} is free again. Click again to change it."

    def waiting(self, ident: str) -> bool:
        return ident in self._waiting

    def show_on(self, note: WaitingNote, ident: str) -> None:
        waiting = self._waiting.get(ident)
        note.show_note(self.note_of(ident), "" if waiting is None else waiting.holder.stop_text)

    def stopped(self) -> list[dict]:
        """The programs that somebody has stopped, as the service publishes them: `pid`, `name`, `at`."""
        return list((self._status or {}).get("stopped") or ())

    def popup_of(self, ident: str) -> BusyPopup | None:
        return self._popups.get(ident)

    def _tell(self) -> None:
        now = ({ident: self.note_of(ident) for ident in (*self._waiting, *self._free)}, self.stopped())
        if now != self._told:
            self._told = now
            self.changed.emit()

    # ---- the status ----------------------------------------------------------------------------------------------
    def set_status(self, status: dict | None, me_pid: int) -> None:
        self._status, self._me_pid = status, me_pid
        for ident in list(self._waiting):
            self._look_after(ident)
        listed = _instruments(status)
        self._free = {ident for ident in self._free if ident in listed and _control(listed[ident]).get("controller") is None}
        for ident, (reached, _timer) in list(self._expected.items()):
            if reached(holder_of(status, ident, me_pid)):
                self._no_longer_expected(ident)
        self._tell()

    def _expect(self, ident: str, reached: Callable[[Holder | None], bool], too_late: Callable[[], None]) -> None:
        self._no_longer_expected(ident)

        def give_up() -> None:
            self._no_longer_expected(ident)
            too_late()
        self._expected[ident] = reached, self._timer(LOOK_S, give_up)
        self._expected[ident][1].start()

    def _no_longer_expected(self, ident: str) -> None:
        if ident in self._expected:
            self._expected.pop(ident)[1].stop()

    def _timer(self, seconds: float, then: Callable[[], None]) -> QTimer:
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.setInterval(round(seconds * 1000))
        timer.timeout.connect(then)
        timer.timeout.connect(timer.deleteLater)
        return timer

    # ---- asking --------------------------------------------------------------------------------------------------
    def ask(self, ident: str, what: str) -> None:
        """Somebody wants to change `what` of it, and another program controls it: nothing was sent."""
        def ask(holder: Holder | None) -> bool:
            if holder is None:
                return False
            popup = self._popup(holder, what)
            if not popup.stopping:
                popup.ask(holder, also_controlled(self._status, holder), what)
                if "stopped" not in (self._status or {}):
                    popup.show_error(_TOO_OLD)
            popup.bring_up()
            return True
        if not ask(holder_of(self._status, ident, self._me_pid)):
            self._expect(ident, ask, lambda: self.message.emit(
                f"{ident}: another program was using it just then. {_not_done(what)}. Click again."))

    def _popup(self, holder: Holder, what: str = "") -> BusyPopup:
        ident = holder.instrument
        if ident not in self._popups:
            popup = self._popups[ident] = BusyPopup(holder, [], what, self._window)
            popup.wait.connect(lambda: self._wait(popup.holder))
            popup.stop.connect(lambda: self._stop(popup.holder))
        return self._popups[ident]

    # ---- waiting -------------------------------------------------------------------------------------------------
    def _wait(self, holder: Holder) -> None:
        ident = holder.instrument
        self.do_not_wait(ident)
        self._free.discard(ident)
        self._waiting[ident] = _Waiting(holder, self._timer(FREE_FOR_S, partial(self._is_free, ident)))
        self._look_after(ident)
        self._tell()

    def _look_after(self, ident: str) -> None:
        waiting, holder = self._waiting[ident], holder_of(self._status, ident, self._me_pid)
        if self._status is not None and ident not in _instruments(self._status):
            self._drop(ident)                               # it was removed
        elif self._status is None:
            waiting.timer.stop()                            # nobody can say who has it
        elif holder is not None:
            waiting.timer.stop()
            waiting.holder = holder
        elif not waiting.timer.isActive():
            waiting.timer.start()

    def _is_free(self, ident: str) -> None:
        self._waiting.pop(ident, None)
        self._free.add(ident)
        self.message.emit(self.note_of(ident))
        self._tell()

    def _drop(self, ident: str) -> None:
        if (waiting := self._waiting.pop(ident, None)) is not None:
            waiting.timer.stop()
            waiting.timer.deleteLater()

    def do_not_wait(self, ident: str) -> None:
        self._drop(ident)
        self._tell()

    def forget(self, ident: str) -> None:
        """Its card has gone, or somebody is changing it: what was said about it is over."""
        self._no_longer_expected(ident)
        self._free.discard(ident)
        if ident in self._popups and not self._popups[ident].stopping:
            self._popups[ident].hide()
        self.do_not_wait(ident)

    # ---- stopping ------------------------------------------------------------------------------------------------
    def stop(self, ident: str) -> None:
        """Whoever controls it now (the button on its card)."""
        holder = holder_of(self._status, ident, self._me_pid)
        if holder is not None:
            self._stop(holder)

    def _stop(self, holder: Holder) -> None:
        popup = self._popup(holder)
        if popup.stopping:
            return popup.bring_up()
        popup.holder = holder
        popup.show_stopping()
        popup.bring_up()
        self._in_background(partial(self._ask_to_stop, holder.instrument, holder.session, holder.pid),
                            partial(self._has_answered, holder, popup))

    def _has_answered(self, holder: Holder, popup: BusyPopup, stopping: Stopping | None, error: Exception | None) -> None:
        if isinstance(error, StaleDecision):
            return self._has_changed(holder, popup, error)
        if error is not None:
            popup.show_error(str(error))
            return popup.bring_up()
        for ident in [ident for ident, waiting in self._waiting.items() if holder.is_of(waiting.holder)]:
            self._drop(ident)
        popup.show_results(stopping, {ident for ident, entry in _instruments(self._status).items() if "io" in entry})
        if all(r.outcome == "confirmed" for r in stopping.results) and not popup.isVisible():
            self.message.emit(f"{stopping.program.name} is stopped, and everything it had switched on is off.")
        else:
            popup.bring_up()                           # also if it was closed meanwhile: somebody has to see that
        self._tell()

    def _has_changed(self, holder: Holder, popup: BusyPopup, error: Exception) -> None:
        """Another program has it by now, or none: nothing was stopped. The status may not show that yet."""
        ident = holder.instrument

        def show(now: Holder | None) -> bool:
            if self._status is None or now is not None and now.session == holder.session:
                return False
            if now is None:
                popup.show_free()
            else:
                popup.ask_again(now, also_controlled(self._status, now))
            popup.bring_up()
            return True

        def give_up() -> None:
            popup.show_error(str(error))
            popup.bring_up()
        if not show(holder_of(self._status, ident, self._me_pid)):
            self._expect(ident, show, give_up)

    def allow(self, pid: int) -> None:
        """The stopped program may change things again. The line that names it goes once the service says so."""
        def done(_result: Any, error: Exception | None) -> None:
            if error is not None:
                self.message.emit(f"The program could not be allowed again: {error}")
        self._in_background(partial(self._ask_to_allow, pid), done)

    def _in_background(self, ask: Callable[[], Any], done: Callable[[Any, Exception | None], None]) -> None:
        """Not a daemon: if MetriDeck is closed meanwhile, the program is still stopped before MetriDeck has ended."""
        def run() -> None:
            result, error = None, None
            try:
                result = ask()
            except Exception as exc:  # noqa: BLE001 - it is shown
                error = exc
            with contextlib.suppress(RuntimeError):         # the window has gone, and nobody listens
                self._answered.emit(done, result, error)
        threading.Thread(target=run, name="metrideck-stop-a-program").start()

    @Slot(object, object, object)
    def _hand_over(self, done: Callable[[Any, Exception | None], None], result: Any, error: Exception | None) -> None:
        if not self._over:
            done(result, error)

    def shutdown(self) -> None:
        self._over = True
        for ident in {*self._waiting, *self._expected, *self._popups}:
            self._no_longer_expected(ident)
            self._drop(ident)
        for popup in self._popups.values():
            popup.hide()


# ---- on a card, and on a tab ---------------------------------------------------------------------------------------
class WaitingNote(QWidget):
    """On the card of a supply, a load or a board: who is waited for, or that it is free again."""

    stop, do_not_wait = Signal(), Signal()

    def __init__(self) -> None:
        super().__init__()
        self._label = QLabel()
        self._buttons = QPushButton(), QPushButton("Do not wait")
        self._buttons[0].clicked.connect(lambda: self.stop.emit())
        self._buttons[1].clicked.connect(lambda: self.do_not_wait.emit())
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self._label)
        for button in self._buttons:
            row.addWidget(button)
        row.addStretch(1)
        self.show_note("")

    def show_note(self, text: str, stop_text: str = "") -> None:
        """`stop_text`: what the button says that stops it. Empty: nobody is waited for."""
        self._label.setText(text)
        self._buttons[0].setText(stop_text)
        for button in self._buttons:
            button.setVisible(bool(stop_text))
        self.setVisible(bool(text))

    def apply_theme(self, dark: bool) -> None:
        self._label.setStyleSheet(colours.style("amber", dark) + " font-weight: 600;")


class StoppedBar(QWidget):
    """At the top of a tab: which programs are stopped, each with the way back."""

    def __init__(self, busy: Busy) -> None:
        super().__init__()
        self._busy = busy
        self._shown: list[dict] = []
        self._rows = QVBoxLayout(self)
        self._rows.setContentsMargins(0, 0, 0, 0)
        self._rows.setSpacing(4)
        busy.changed.connect(self._refresh)
        self.setVisible(False)
        self._refresh()

    def _refresh(self) -> None:
        stopped = self._busy.stopped()
        if stopped == self._shown:
            return
        self._shown = stopped
        while (item := self._rows.takeAt(0)) is not None:
            item.widget().hide()
            item.widget().deleteLater()
        for program in stopped:
            line = QWidget()
            row = QHBoxLayout(line)
            row.setContentsMargins(0, 0, 0, 0)
            label = QLabel(f"{program['name']} is stopped")
            label.setToolTip("Nothing it sends is carried out, except switching off, until you allow it again or start it anew.")
            allow = QPushButton("Allow again")
            allow.clicked.connect(partial(self._allow, program["pid"]))
            row.addWidget(label)
            row.addWidget(allow)
            row.addStretch(1)
            self._rows.addWidget(line)
            line.show()
        self.setVisible(bool(stopped))

    def _allow(self, pid: int, _checked: bool = False) -> None:
        self._busy.allow(pid)
