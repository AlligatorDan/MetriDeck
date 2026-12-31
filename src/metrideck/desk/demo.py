"""Isolated first-run demonstration data and controls."""
from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import platformdirs

from ..drivers.loader import REGISTRY
from ..errors import DsoError
from ..instruments.registry import HANTEK, InstrumentConfig, instruments_path
from ..waveform import Capture, Trace
from . import demo_script
from ..config import DeskConfig
from .demo_boards import SimulatedBoards, write_files
from ..records.library import Library

# The demo's instrument list: its own service simulates all of them. The ports and addresses are labels only (192.0.2.x
# belongs to nobody), and the demo's list and its folder of descriptions are separate from the owner's.
HANTEK_ENTRY = HANTEK
SIMULATED_METER = InstrumentConfig("fluke123", "fluke123", "COM9")
SIMULATED_199C = InstrumentConfig("fluke199c", "fluke199c", "COM10")
SIMULATED_LCR = InstrumentConfig("openlcr", "openlcr", "COM11")
SIMULATED_SUPPLY = demo_script.SUPPLY
SIMULATED_LOAD = InstrumentConfig("sdl1020x", "siglent-sdl1020x", address="tcp://192.0.2.11:5025")
SIMULATED_FIXTURE = demo_script.FIXTURE
SIMULATED_RELAYS = InstrumentConfig("relays", "demo-relays", "COM13")
DEMO_INSTRUMENTS = (SIMULATED_METER, SIMULATED_199C, SIMULATED_LCR, SIMULATED_SUPPLY, SIMULATED_LOAD, SIMULATED_FIXTURE,
                    SIMULATED_RELAYS)
ENV_KEYS = ("METRIDECK_SERVICE_DIR", "METRIDECK_SERVICE_EXTRA_ARGS", "METRIDECK_DESK_CONFIG",
            "METRIDECK_INSTRUMENTS", "METRIDECK_PROFILES_DIR")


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
    (root / "profiles").mkdir(exist_ok=True)
    write_files(root / "profiles")
    os.environ["METRIDECK_PROFILES_DIR"] = str(root / "profiles")
    REGISTRY.reload()
    registry_path().write_text(json.dumps(
        {"format": 1, "instruments": [
            {key: value for key in ("id", "model", "port", "address") if (value := getattr(config, key)) is not None}
            for config in DEMO_INSTRUMENTS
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
    from ..outputs.sim import SimInstrument
    from ..service.bare_port import open_no_port
    from ..service.endpoint import try_lock_file, unlock_file
    from ..service.server import ScopeService

    saved = {key: os.environ.get(key) for key in ENV_KEYS}
    with TemporaryDirectory(prefix="metrideck-demo-") as temp:
        endpoint_dir = Path(temp)
        root = demo_root()            # the demo's own folder, settled here: see `load_registry` below
        fake = FakeTransport()
        supplies: dict[str, SimInstrument] = {}         # by id: one stays as it is while nobody is connected to it
        boards = SimulatedBoards()

        def open_fake(resource, timeout):
            fake.closed = False
            return fake

        def open_simulated(config: InstrumentConfig):
            described = REGISTRY.get(config.model)
            if described is not None and described.io is not None:
                return boards.connect(config)
            if described is not None and described.model.capabilities & {"power_stimulus", "electronic_load"}:
                if config.id not in supplies:
                    supplies[config.id] = SimInstrument(described.profile)
                return supplies[config.id].connect()
            if config.model == "openlcr":
                return FakeLCRLink()
            if config.model in ("fluke199c", "fluke192c", "fluke196c", "fluke215c", "fluke225c"):
                # as the bench meter: AUTO refuses edits, and register 15 holds a MANUAL setup to leave it by
                return fake_199c_link(auto_refuses_writes=True, manual_register=15)
            return fake_123_link()

        def open_port(profile, endpoint: str, board: InstrumentConfig | None):
            """For a terminal: of a simulated board only."""
            return open_no_port(profile, endpoint, board) if board is None else boards.connect(board)

        letting_go = threading.Lock()

        def let_go(lock, locked: threading.Event) -> None:
            with letting_go:
                if locked.is_set():
                    locked.clear()
                    with suppress(OSError):
                        unlock_file(lock)

        def let_go_when_stopped(service, lock, locked: threading.Event) -> None:
            """`metrideck service --stop` can end the service of a demo that stays open: another may start then."""
            service.wait()
            let_go(lock, locked)

        # `load_registry` is what a reload reads: without it the demo's service keeps the meters it started
        # with, and Add instrument in the demo would only work after a restart. `open_fluke_link` answers every
        # instrument with a simulated one, so whatever is added in the demo is something the demo can actually use. The
        # path is the one `configure` writes this list to, read here once: a reload happens later, by which
        # time `METRIDECK_INSTRUMENTS` may belong to something else entirely.
        service = None
        lock = open(endpoint_dir / "service.lock", "a+b")
        locked = threading.Event()              # while it is ours
        try:
            if not try_lock_file(lock):
                raise DsoError(f"another service is running in {endpoint_dir}")
            locked.set()
            cfg = configure(root, endpoint_dir=endpoint_dir)        # first: the service reads the descriptions
            service = ScopeService(open_fake, endpoint_dir=endpoint_dir, idle_s=None,
                                   instruments=[HANTEK_ENTRY, *DEMO_INSTRUMENTS],
                                   open_fluke_link=open_simulated, open_port=open_port,
                                   load_registry=lambda: load_instruments(root / "instruments.json", strict=True))
            service.start()
            threading.Thread(target=let_go_when_stopped, args=(service, lock, locked), name="demo-service-lock",
                             daemon=True).start()
            yield cfg
        finally:
            try:
                if service is not None:
                    service.stop()
            finally:
                let_go(lock, locked)
                lock.close()
                for key, value in saved.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
                REGISTRY.reload()


def sample(library: Library):
    """Create a new sample; library's atomic naming preserves all existing records."""
    volts = np.zeros(2000)
    volts[1000:1010] = 2.0
    cap = Capture({1: Trace(1, volts, 1_000_000, 1.0, 0.0)}, True)
    return library.save_capture(cap, name="Demo glitch", settings={},
                                notes="Simulated 2 V, 10 microsecond pulse at the trigger.")


def install_controls(win) -> None:
    from PySide6.QtWidgets import QLabel, QPushButton, QSizePolicy, QToolBar

    from .demo_bar import ScriptButton

    # the demo answers its own simulated meters, so Add instrument must not go looking for real ones
    win.instruments_page.set_demo(True)
    if hasattr(win, "meters_page"):
        win.meters_page.set_demo(True)
    win.setWindowTitle(win.windowTitle() + " — Demo")
    win.library_tab.folders_button.hide()
    bar = QToolBar("Demo guide", win)
    bar.setMovable(False)
    win.addToolBar(bar)
    guide = QLabel("Everything here is simulated. Try Waveforms, Meters, Supplies & Loads and I/O, alone or beside the "
                   "demo script, or export the glitch sample from Report.")
    guide.setWordWrap(True)
    guide.setFixedHeight(2 * guide.fontMetrics().lineSpacing() + 4)     # (a tool bar would take six lines for it)
    guide.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
    bar.addWidget(guide)
    bar.addWidget(ScriptButton(win))
    button = QPushButton("Open glitch sample")
    bar.addWidget(button)

    def open_sample():
        win._on_open_external(sample(win.library))

    button.clicked.connect(open_sample)
