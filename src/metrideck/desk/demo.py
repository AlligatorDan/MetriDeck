"""Isolated first-run demonstration data and controls."""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import platformdirs

from ..instruments.registry import HANTEK, InstrumentConfig, instruments_path
from ..waveform import Capture, Trace
from .config import DeskConfig
from .library import Library

# The demo's instrument list, and the meters its own service simulates. The ports are labels only:
# the demo service answers them with simulated hardware, and the demo's list is separate from the owner's.
HANTEK_ENTRY = HANTEK
SIMULATED_METER = InstrumentConfig("fluke123", "fluke123", "COM9")
SIMULATED_199C = InstrumentConfig("fluke199c", "fluke199c", "COM10")
SIMULATED_LCR = InstrumentConfig("openlcr", "openlcr", "COM11")
DEMO_METERS = (SIMULATED_METER, SIMULATED_199C, SIMULATED_LCR)
ENV_KEYS = ("METRIDECK_SERVICE_DIR", "METRIDECK_SERVICE_EXTRA_ARGS", "METRIDECK_DESK_CONFIG",
            "METRIDECK_INSTRUMENTS")


def demo_root() -> Path:
    env = os.environ.get("METRIDECK_DEMO_DIR")
    if env:
        return Path(env)
    return platformdirs.user_data_path("MetriDeck Demo", appauthor=False)


def registry_path() -> Path:
    """The instrument list the demo (and its service) reads: its own folder, never the owner's."""
    return Path(os.environ.get("METRIDECK_INSTRUMENTS") or instruments_path())


def configure(root: Path, *, endpoint_dir: Path | None = None) -> DeskConfig:
    root = Path(root)
    endpoint_dir = endpoint_dir if endpoint_dir is not None else root / "service"
    root.mkdir(parents=True, exist_ok=True)
    endpoint_dir.mkdir(parents=True, exist_ok=True)
    os.environ["METRIDECK_SERVICE_DIR"] = str(endpoint_dir)
    os.environ["METRIDECK_SERVICE_EXTRA_ARGS"] = "--fake --no-tray --idle-minutes 1"
    os.environ["METRIDECK_DESK_CONFIG"] = str(root / "desk.json")
    os.environ["METRIDECK_INSTRUMENTS"] = str(root / "instruments.json")
    registry_path().write_text(json.dumps(
        {"format": 1, "instruments": [
            {"id": meter.id, "model": meter.model, "port": meter.port} for meter in DEMO_METERS
        ]}, indent=2), encoding="utf-8")
    cfg = DeskConfig.load(root / "desk.json")
    cfg.captures_dir = root / "captures"
    cfg.reports_dir = root / "reports"
    cfg.logs_dir = root / "logs"
    # Write it down, so the folders are the demo's for anything that reads the config later rather than
    # being handed this object: the `DeskConfig.load()` a window does on its own in this process, and a
    # child process started from the demo, which inherits its environment (`METRIDECK_DESK_CONFIG`
    # included). A command started in a terminal of its own is not part of that: it has its own
    # environment, and it reads whatever config its own environment points at.
    cfg.save()
    return cfg


@contextmanager
def session():
    """Use a new endpoint owned by this process for the lifetime of the demo."""
    from ..fake import FakeTransport
    from ..instruments.fluke.sim123 import fake_link as fake_123_link
    from ..instruments.fluke.sim199c import fake_link as fake_199c_link
    from ..instruments.openlcr.fake import FakeLCRLink
    from ..instruments.registry import load_instruments
    from ..service.server import ScopeService

    saved = {key: os.environ.get(key) for key in ENV_KEYS}
    with TemporaryDirectory(prefix="metrideck-demo-") as temp:
        endpoint_dir = Path(temp)
        root = demo_root()            # the demo's own folder, settled here: see `load_registry` below
        fake = FakeTransport()

        def open_fake(resource, timeout):
            fake.closed = False
            return fake

        def open_demo_meter(config: InstrumentConfig):
            if config.model == "openlcr":
                return FakeLCRLink()
            if config.model in ("fluke199c", "fluke192c", "fluke196c", "fluke215c", "fluke225c"):
                # as the bench meter: AUTO refuses edits, and register 15 holds a MANUAL setup to leave it by
                return fake_199c_link(auto_refuses_writes=True, manual_register=15)
            return fake_123_link()

        # `load_registry` is what a reload reads: without it the demo's service keeps the meters it started
        # with, and Add instrument in the demo would only work after a restart. `open_fluke_link` answers every
        # meter with a simulated one, so a meter added in the demo is a meter the demo can actually use. The
        # path is the one `configure` writes this list to, read here once: a reload happens later, by which
        # time `METRIDECK_INSTRUMENTS` may belong to something else entirely.
        service = ScopeService(open_fake, endpoint_dir=endpoint_dir, idle_s=None,
                               instruments=[HANTEK_ENTRY, *DEMO_METERS],
                               open_fluke_link=open_demo_meter,
                               load_registry=lambda: load_instruments(root / "instruments.json", strict=True))
        try:
            cfg = configure(root, endpoint_dir=endpoint_dir)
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

    # the demo answers its own simulated meters, so Add instrument must not go looking for real ones
    win.instruments_page.set_demo(True)
    if hasattr(win, "meters_page"):
        win.meters_page.set_demo(True)
    if hasattr(win, "supplies_page"):
        win.supplies_page.set_demo(True)
    win.setWindowTitle(win.windowTitle() + " — Demo")
    win.library_tab.folders_button.hide()
    bar = QToolBar("Demo guide", win)
    bar.setMovable(False)
    win.addToolBar(bar)
    guide = QLabel("Demo bench (Hantek + Fluke 123 + Fluke 199C + OpenLCR). Capture a frame in Waveforms, "
                   "explore live readouts & sweeps in Meters, or open the glitch sample and export from Report.")
    guide.setWordWrap(True)
    guide.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
    bar.addWidget(guide)
    button = QPushButton("Open glitch sample")
    bar.addWidget(button)

    def open_sample():
        win._on_open_external(sample(win.library))

    button.clicked.connect(open_sample)
