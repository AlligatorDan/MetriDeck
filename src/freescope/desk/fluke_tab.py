"""Download a Fluke waveform independently of the Hantek scope service."""
from __future__ import annotations

from contextlib import closing

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

from ..errors import FlukeRejected
from ..instruments.fluke import Fluke123
from .library import Library
from .plot import WaveformView

CAPTURE_NAME = "Fluke 123 Channel A"
# what the user can do when the meter refuses the waveform query with "execution error" (acknowledge 2)
_NO_WAVEFORM_HINT = ". Enable the Channel A voltage waveform and use a timebase outside Roll mode."


def _read_error(e: Exception) -> str:
    refused = isinstance(e, FlukeRejected) and (e.command, e.ack) == ("QW 11", 2)
    return f"{e}{_NO_WAVEFORM_HINT}" if refused else str(e)


class _Result(QObject):
    ready = Signal(object, object, str)


class _ReadChannelA(QRunnable):
    def __init__(self, library: Library, port: str) -> None:
        super().__init__()
        self.library = library
        self.port = port
        self.result = _Result()

    def run(self) -> None:
        try:
            with closing(Fluke123.open(self.port)) as meter:
                capture, settings = meter.capture("A")
        except Exception as e:
            self.result.ready.emit(None, None, f"Could not read Channel A on {self.port}: {_read_error(e)}")
            return
        settings = {**settings, "Serial port": self.port}
        try:
            record = self.library.save_capture(capture, name=CAPTURE_NAME, settings=settings, client="Fluke 123")
        except Exception as e:
            self.result.ready.emit(capture, None, f"Could not save the capture: {e}")
            return
        self.result.ready.emit(capture, record, "")


class FlukeTab(QWidget):
    capture_saved = Signal(object)
    message = Signal(str)

    def __init__(self, library: Library) -> None:
        super().__init__()
        self.library = library
        self._pool = QThreadPool(self)
        self._task: _ReadChannelA | None = None
        self.port = QLineEdit()
        self.port.setPlaceholderText("COM6")
        self.port.setAccessibleName("Fluke serial port")
        label = QLabel("Serial &port")
        label.setBuddy(self.port)
        self.capture_button = QPushButton("Capture Channel A")
        self.capture_button.setEnabled(False)
        self.capture_button.clicked.connect(self._capture)
        self.port.returnPressed.connect(self._capture)
        self.port.textChanged.connect(self._update_controls)
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        self.view = WaveformView()
        self.view.set_empty_text("Select the serial port connected to the Fluke 123 and capture Channel A.")
        controls = QHBoxLayout()
        controls.addWidget(label)
        controls.addWidget(self.port)
        controls.addWidget(self.capture_button)
        layout = QVBoxLayout(self)
        layout.addLayout(controls)
        layout.addWidget(self.status)
        layout.addWidget(self.view, 1)

    def apply_theme(self, dark: bool) -> None:
        self.view.apply_theme(dark)

    def _update_controls(self) -> None:
        idle = self._task is None
        self.port.setEnabled(idle)
        self.capture_button.setEnabled(idle and bool(self.port.text().strip()))

    def _capture(self) -> None:
        port = self.port.text().strip()
        if self._task is not None or not port:
            return
        self.status.setText(f"Reading Channel A on {port}…")
        self._task = _ReadChannelA(self.library, port)
        self._task.result.ready.connect(self._on_result, Qt.QueuedConnection)
        self._update_controls()
        self._pool.start(self._task)

    def _on_result(self, capture, record, error: str) -> None:
        self._task = None
        self._update_controls()
        if capture is not None:
            self.view.set_capture_info(CAPTURE_NAME, capture)
            self.view.show_capture(capture)
        if error:
            self.status.setText(error)
            self.message.emit(error)
        else:
            self.status.setText("Saved to Library. Channel A is stored as CH1.")
            self.capture_saved.emit(record)

    def shutdown(self) -> None:
        self._pool.waitForDone()
