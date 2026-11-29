"""The scope service's tray icon: green (free), amber (held), red (USB error / not connected)."""
from __future__ import annotations

import os
import subprocess
import sys
import threading

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QAction, QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from .server import ScopeService
from .theme import apply_dark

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


class ServiceTray(QObject):
    """Tray icon for an in-process ScopeService. Status changes arrive on service threads and are
    marshalled to the Qt thread by a signal; `stopped` fires (on the Qt thread) when the service ends."""

    _changed = Signal()
    stopped = Signal()

    def __init__(self, service: ScopeService, app: QApplication):
        super().__init__()
        self._service = service
        self._app = app
        self._closed = False
        self._emit_lock = threading.Lock()      # emits from service threads never race close()
        self._status: dict = {}
        apply_dark(app)
        self._tray = QSystemTrayIcon(_icon("green"))
        menu = QMenu()
        self._desk = QAction("Open Scope Desk", menu)
        self._desk.triggered.connect(self.open_desk)
        clients = QAction("Show clients", menu)
        clients.triggered.connect(self.show_clients)
        stop = QAction("Stop service", menu)
        stop.triggered.connect(self.stop_service)
        for a in (self._desk, clients, stop):
            menu.addAction(a)
        self._menu, self._actions = menu, (self._desk, clients, stop)
        self._tray.setContextMenu(menu)
        self._color = "green"
        self._changed.connect(self.refresh)
        self._remove_listener = service.add_change_listener(self._notify)   # service threads; queued to this thread
        self.refresh()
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
        st = self._service.status()
        self._status = st
        holder = st.get("holder")
        if st.get("usb") == "error":
            colour, tip = "red", "Scope not connected"
        elif holder is not None:
            colour, tip = "amber", f"In use by {holder['name']} (PID {holder['pid']})"
        else:
            colour, tip = "green", "Scope free"
        if colour != self._color:
            self._color = colour
            self._tray.setIcon(_icon(colour))
        self._tray.setToolTip(tip)

    def tooltip(self) -> str:
        return self._tray.toolTip()

    def color_name(self) -> str:
        return self._color

    def client_count(self) -> int:
        return len(self._status.get("clients", []))

    # ---- actions -------------------------------------------------------------------------
    def open_desk(self) -> None:
        """Start Scope Desk as its own detached process (it outlives the tray)."""
        exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        if not os.path.exists(exe):
            exe = sys.executable
        flags = 0
        if os.name == "nt":
            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            subprocess.Popen([exe, "-m", "hantek_dso2000.desk"], creationflags=flags, close_fds=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            QMessageBox.warning(None, "Scope Desk", f"Could not start Scope Desk: {e}")

    def show_clients(self) -> None:
        clients = self._service.status()["clients"]
        text = "\n".join(f"{c['name']} (PID {c['pid']})" for c in clients) or "No programs connected."
        QMessageBox.information(None, "Scope service clients", text)

    def stop_service(self) -> None:
        clients = self._service.status()["clients"]
        if clients:
            names = ", ".join(f"{c['name']} (PID {c['pid']})" for c in clients)
            answer = QMessageBox.question(None, "Stop scope service",
                                          f"These programs are connected: {names}.\nStop the service anyway?")
            if answer != QMessageBox.StandardButton.Yes:
                return
        # off the Qt thread: stop() joins connection threads and must never freeze the UI
        threading.Thread(target=self._service.stop, name="tray-stop", daemon=True).start()

    def close(self) -> None:
        with self._emit_lock:
            self._closed = True
        self._remove_listener()
        self._watcher.join(1.0)
        self._tray.hide()
