"""The button in the bar of the demo that starts its script (`demo_script.py`)."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QProcess, Slot
from PySide6.QtWidgets import QPushButton

from . import demo_script

_TEXT, _RUNS = "Demo script", "Demo script is running"


class ScriptButton(QPushButton):
    """One at a time, as a program of its own. It ends with the window (`win`), which is told if something went wrong."""

    def __init__(self, win) -> None:
        super().__init__(_TEXT)
        self._win = win
        self._ends_with_the_window = False
        self._process = QProcess(self)
        self._process.setStandardOutputFile(QProcess.nullDevice())
        self._process.finished.connect(self._has_ended)
        self._process.errorOccurred.connect(self._has_failed)
        self.setToolTip("Starts a small Python script that uses the simulated supply and a relay of the fixture for a "
                        "minute: try to switch them yourself meanwhile, and wait for the script or stop it.")
        self.clicked.connect(self._start)
        win.installEventFilter(self)

    @Slot()
    def _start(self) -> None:
        program, *args = demo_script.command()
        self._shows(running=True)
        self._process.start(program, args)

    def _shows(self, *, running: bool) -> None:
        self.setText(_RUNS if running else _TEXT)
        self.setEnabled(not running)

    @Slot(int)
    def _has_ended(self, code: int) -> None:
        self._shows(running=False)
        said = bytes(self._process.readAllStandardError()).decode("utf-8", errors="replace").split("\n")
        if code and not self._ends_with_the_window:
            self._win.show_message("Demo script: " + next((line.strip() for line in reversed(said) if line.strip()),
                                                          f"it ended with code {code}"))

    @Slot(QProcess.ProcessError)
    def _has_failed(self, error: QProcess.ProcessError) -> None:
        if error == QProcess.ProcessError.FailedToStart:            # (after the others `finished` follows)
            self._shows(running=False)
            self._win.show_message(f"Demo script: {self._process.errorString()}")

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt's name
        """The window closes: what the script has on goes off first, so that there is nothing to ask about."""
        if watched is self._win and event.type() == QEvent.Type.Close and self._process.state() != QProcess.ProcessState.NotRunning:
            self._ends_with_the_window = True
            self._process.kill()
            self._process.waitForFinished(3000)
        return super().eventFilter(watched, event)
