"""The scope service's tray icon: green (free), amber (held), red (USB error / not connected, or an instrument in
error). With more instruments than the Hantek the tooltip has a line for each.

The service is there for the instruments, and goes on whatever is wrong with its icon."""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QAction, QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from ..desk.launch import apply_app_icon
from ..desk.safe_state import SafeStateButton, SafeStateWindow
from ..instruments.models import MODELS, get_model
from ..instruments.registry import HANTEK
from .bench import with_what_is_not_there
from .server import ScopeService
from .theme import apply_dark

log = logging.getLogger(__name__)

_COLOURS = {"green": QColor(60, 180, 75), "amber": QColor(245, 166, 35), "red": QColor(220, 60, 60)}


def _icon(name: str) -> QIcon:
    pm = QPixmap(32, 32)
    pm.fill(QColor(0, 0, 0, 0))
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setBrush(_COLOURS[name])
    painter.setPen(QColor(20, 20, 20))
    painter.drawEllipse(3, 3, 26, 26)
    painter.end()
    return QIcon(pm)


def _summary(status: dict) -> tuple[str, str]:
    """The icon's colour and tooltip for a protocol-2 status: red if any instrument is in error, else amber if
    any is held, else green."""
    instruments = status["instruments"]
    problems = [f"{ident}: {error}" for ident, error in status.get("unusable", {}).items()]
    problems.extend(f"{board['model']} ({board['endpoint']}): unconfirmed outputs {', '.join(board['outputs'])}"
                    for board in status.get("io_left", ()))
    if len(instruments) == 1 and not problems:                    # only the Hantek
        holder = status["holder"]
        if status["usb"] == "error":
            return "red", "Scope not connected"
        if holder is not None:
            return "amber", f"In use by {holder['name']} (PID {holder['pid']})"
        return "green", "Scope free"
    lines, in_error, held = problems, bool(problems), False
    for ident, entry in instruments.items():
        if ident == HANTEK.id:                   # its entry says how USB is, and gives no message
            name = MODELS[HANTEK.model].display_name
            error = "not connected" if entry["usb"] == "error" else None
        else:
            model = get_model(entry["model"])        # (None: its description file is gone, or cannot be read)
            name = f"{entry['model'] if model is None else model.display_name} ({entry['port']})"
            error = " ".join(str(entry["error"]).split()) if entry["state"] == "error" else None
        if error is not None:
            state, in_error = f"error: {error}", True
        elif (view := entry.get("io") or entry.get("outputs") or {}).get("latched"):
            state, held = "locked by Safe State", True
        elif entry["holder"] is not None:
            state, held = f"in use by {entry['holder']['name']} (PID {entry['holder']['pid']})", True
        elif view.get("controller") is not None:
            state, held = f"controlled by {view['controller_name']} (PID {view['controller_pid']})", True
        else:
            state = "free"
        lines.append(f"{name}: {state}")
    return "red" if in_error else "amber" if held else "green", "\n".join(lines)


class ServiceTray(QObject):
    """Tray icon for an in-process ScopeService. Status changes arrive on service threads and are
    marshalled to the Qt thread by a signal; `stopped` fires (on the Qt thread) when the service ends."""

    _changed = Signal()
    _look_failed = Signal(str)
    _looked = Signal(list)          # why it should perhaps not be stopped
    stopped = Signal()

    def __init__(self, service: ScopeService, app: QApplication):
        super().__init__()
        self._service = service
        self._app = app
        self._closed = False
        self._emit_lock = threading.Lock()      # emits from service threads never race close()
        self._status: dict = {}
        self._agreed: set[str] | None = None    # it is being stopped: what the person wants to do that in spite of
        apply_dark(app)
        apply_app_icon(app)                     # its dialogs (Show clients, Stop service) are MetriDeck's; the tray
        self._tray = QSystemTrayIcon(_icon("green"))    # icon itself is the status dot
        menu = QMenu()
        # the button of the desktop, which nobody sees: it asks on a thread of its own, and the window says what became of it
        self._safe = SafeStateButton(lambda by: with_what_is_not_there(service.bench_safe(by, os.getpid())), by="the tray icon")
        self._safe_window = SafeStateWindow(can_enable=False)
        self._safe.finished.connect(self._safe_window.show_stop)
        self._safe.failed.connect(self._safe_window.show_error)
        safe = QAction("Safe State: switch everything off", menu)
        safe.triggered.connect(self._safe.click)
        self._desk = QAction("Open MetriDeck", menu)
        self._desk.triggered.connect(self.open_desk)
        clients = QAction("Show clients", menu)
        clients.triggered.connect(self.show_clients)
        stop = QAction("Stop service", menu)
        stop.triggered.connect(self.stop_service)
        menu.addActions([self._desk, clients])
        menu.addSeparator()           # (it asks no question: apart from what stands beside it)
        menu.addAction(safe)
        menu.addSeparator()
        menu.addAction(stop)
        self._menu, self._actions, self._safe_action = menu, (self._desk, clients, safe, stop), safe
        self._tray.setContextMenu(menu)
        self._color = "green"
        self._changed.connect(self.refresh)
        self._looked.connect(self._stop_or_ask)
        self._look_failed.connect(self._could_not_check)
        self._show()                            # (first of all: what cannot be shown at all has no icon, and no listener)
        self._remove_listener = service.add_change_listener(self._notify)   # service threads; queued to this thread
        self._notify()
        self._tray.show()
        self._watcher = threading.Thread(target=self._watch_stop, name="tray-stop-watch", daemon=True)
        self._watcher.start()

    def _notify(self) -> None:
        with self._emit_lock:
            if not self._closed:
                self._changed.emit()

    def _watch_stop(self) -> None:
        while not self._service.wait(0.1):
            if self._closed:
                return
        with self._emit_lock:
            if not self._closed:
                self.stopped.emit()

    # ---- state ---------------------------------------------------------------------------
    def refresh(self) -> None:
        try:
            self._show()
        except Exception:  # noqa: BLE001 - it stays as it was until the next change
            log.exception("the tray icon cannot show how the service is")

    def _show(self) -> None:
        st = self._service.status_v2()
        self._status = st
        colour, tip = _summary(st)
        if colour != self._color:
            self._color = colour
            self._tray.setIcon(_icon(colour))
        self._tray.setToolTip(tip)
        self._safe_action.setVisible(bool(st.get("io_left") or st.get("unusable")) or
                                    any("outputs" in e or "io" in e for e in st["instruments"].values()))

    def tooltip(self) -> str:
        return self._tray.toolTip()

    def color_name(self) -> str:
        return self._color

    def client_count(self) -> int:
        return len(self._status.get("clients", []))

    # ---- actions -------------------------------------------------------------------------
    @staticmethod
    def _desk_command() -> list[str]:
        if getattr(sys, "frozen", False):
            gui_exe = os.path.join(os.path.dirname(sys.executable), "MetriDeck.exe")
            if os.name == "nt" and os.path.exists(gui_exe):
                return [gui_exe]
            return [sys.executable]
        exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        if os.name != "nt" or not os.path.exists(exe):
            exe = sys.executable
        return [exe, "-m", "metrideck.desk"]

    def open_desk(self) -> None:
        """Start MetriDeck as its own detached process (it outlives the tray)."""
        kwargs: dict = {
            "close_fds": True,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        try:
            subprocess.Popen(self._desk_command(), **kwargs)
        except OSError as e:
            QMessageBox.warning(None, "MetriDeck", f"Could not start MetriDeck: {e}")

    def show_clients(self) -> None:
        clients = self._service.status_v2()["clients"]       # the meters' clients too
        text = "\n".join(f"{c['name']} (PID {c['pid']})" for c in clients) or "No programs connected."
        QMessageBox.information(None, "Scope service clients", text)

    def stop_service(self) -> None:
        """Off the Qt thread, which must never freeze: looking takes a second, and `stop()` joins connection threads."""
        if self._agreed is None:
            self._agreed = set()
            threading.Thread(target=self._look, name="tray-look", daemon=True).start()

    def _could_not_check(self, error: str) -> None:
        self._agreed = None
        QMessageBox.warning(None, "Service still running", f"Could not check whether to stop the service: {error}")

    def _look(self) -> None:
        try:
            clients, warning = self._service.why_not_stop()
        except Exception as exc:
            log.exception("checking whether to stop the service")
            with self._emit_lock:
                if not self._closed:
                    self._look_failed.emit(str(exc))
            return
        why = [f"These programs are connected: {', '.join(clients)}."] if clients else []
        if warning:
            why.append(f"{warning} To switch everything off first, in the right order: metrideck safe.")
        with self._emit_lock:
            if not self._closed:
                self._looked.emit(why)

    def _stop_or_ask(self, why: list[str]) -> None:
        """After a Yes it looks once more: something else may be on by now."""
        assert self._agreed is not None
        ask = not self._agreed.issuperset(why)
        if ask and QMessageBox.question(None, "Stop scope service", "\n".join([*why, "Stop the service anyway?"])) \
                != QMessageBox.StandardButton.Yes:
            self._agreed = None
            return
        self._agreed.update(why)
        threading.Thread(target=self._look if ask else self._service.stop, name="tray-stop", daemon=True).start()

    def close(self) -> None:
        with self._emit_lock:
            self._closed = True
        self._remove_listener()
        self._watcher.join(1.0)
        self._safe_window.hide()
        self._tray.hide()
