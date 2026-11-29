"""Isolated first-run demonstration data and controls."""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from ..waveform import Capture, Trace
from .config import DeskConfig
from .library import Library


def demo_root() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share") / "FreeScope Demo"


def configure(root: Path, *, endpoint_dir: Path | None = None) -> DeskConfig:
    root = Path(root)
    endpoint_dir = endpoint_dir if endpoint_dir is not None else root / "service"
    endpoint_dir.mkdir(parents=True, exist_ok=True)
    os.environ["FREESCOPE_SERVICE_DIR"] = str(endpoint_dir)
    os.environ["FREESCOPE_SERVICE_EXTRA_ARGS"] = "--fake --no-tray --idle-minutes 1"
    os.environ["FREESCOPE_DESK_CONFIG"] = str(root / "desk.json")
    cfg = DeskConfig.load(root / "desk.json")
    cfg.captures_dir = root / "captures"
    cfg.reports_dir = root / "reports"
    return cfg


@contextmanager
def session():
    """Use a new endpoint owned by this process for the lifetime of the demo."""
    from ..fake import FakeTransport
    from ..service.server import ScopeService

    saved = {key: os.environ.get(key) for key in ("FREESCOPE_SERVICE_DIR", "FREESCOPE_SERVICE_EXTRA_ARGS", "FREESCOPE_DESK_CONFIG")}
    with TemporaryDirectory(prefix="freescope-demo-") as temp:
        endpoint_dir = Path(temp)
        fake = FakeTransport()

        def open_fake(resource, timeout):
            fake.closed = False
            return fake

        service = ScopeService(open_fake, endpoint_dir=endpoint_dir, idle_s=None)
        try:
            cfg = configure(demo_root(), endpoint_dir=endpoint_dir)
            service.start()
            yield cfg
        finally:
            try:
                service.stop()
            finally:
                for key, value in saved.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value


def sample(library: Library):
    """Create a new sample; library's atomic naming preserves all existing records."""
    volts = np.zeros(2000)
    volts[1000:1010] = 2.0
    cap = Capture({1: Trace(1, volts, 1_000_000, 1.0, 0.0)}, True)
    return library.save_capture(cap, name="Demo glitch", settings={},
                                notes="Simulated 2 V, 10 microsecond pulse at the trigger.")


def install_controls(win) -> None:
    from PySide6.QtWidgets import QLabel, QPushButton, QSizePolicy, QToolBar

    win.setWindowTitle(win.windowTitle() + " — Demo")
    win.library_tab.folders_button.hide()
    bar = QToolBar("Demo guide", win)
    bar.setMovable(False)
    win.addToolBar(bar)
    guide = QLabel("Demo. Capture a frame, then open the sample. In Find events, set Narrower than to 20u, "
                   "run the analysis, and export from Report.")
    guide.setWordWrap(True)
    guide.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
    bar.addWidget(guide)
    button = QPushButton("Open glitch sample")
    bar.addWidget(button)

    def open_sample():
        win._on_open_external(sample(win.library))

    button.clicked.connect(open_sample)
