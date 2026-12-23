"""One simulated supply or load behind one engine, as the service has it, and a panel in front of it: every panel
connection is a session of its own, and "another program" is a session with another PID on the same engine."""
from __future__ import annotations

import contextlib
import os
from unittest import mock

from PySide6.QtCore import QThreadPool

from metrideck.desk.scpi_panel import ScpiInstrumentPanel, urgent_pool
from metrideck.drivers.loader import REGISTRY
from metrideck.errors import DsoError, ServiceGone
from metrideck.instruments.registry import InstrumentConfig
from metrideck.outputs.driver import LoadDriver, LocalBackend, SupplyDriver, _VirtualClock
from metrideck.outputs.engine import OutputEngine
from metrideck.outputs.profile import compiled
from metrideck.outputs.sim import SimInstrument
from metrideck.outputs.wire import to_wire

from outputs.rig import Pause

SCRIPT_PID = 4120
SUPPLY, LOAD = "siglent-spd3303x", "siglent-sdl1020x"


class _Backend(LocalBackend):
    """A session as the desktop has it through the service: `Instrument.cut` drops the connection."""

    def __init__(self, owner: "Instrument", **kw) -> None:
        self._owner = owner
        super().__init__(owner.engine, owns_engine=False, **kw)

    def _check(self) -> None:
        if self._owner.cut:
            self.lost = True
            raise ServiceGone("lost connection to the scope service")

    def view(self):
        self._check()
        return super().view()

    def status(self, **kw):
        self._check()
        return super().status(**kw)

    def apply(self, *a, **kw):
        self._check()
        return super().apply(*a, **kw)

    def apply_load(self, *a, **kw):
        self._check()
        return super().apply_load(*a, **kw)


class Instrument:
    """`sent`: every command that reached it. The panel's next connection goes to the one made last."""

    def __init__(self, monkeypatch, model: str) -> None:
        self.model, self.profile = model, REGISTRY.get(model).profile
        self.sim = SimInstrument(self.profile)
        clock = _VirtualClock()
        self.engine = OutputEngine(compiled(self.profile), self.sim.connect, instrument_id=model, clock=clock,
                                   sleep=clock.sleep)
        self.cls = SupplyDriver if self.profile.archetype == "power_stimulus" else LoadDriver
        self.sent: list[str] = []
        self.gate: tuple[str, Pause] | None = None
        self.opened, self.cut = 0, False
        self.cannot_open: Exception | None = None
        self.scripts: list = []
        self.sim.hook = self.heard
        monkeypatch.setattr(REGISTRY, "open_driver", self.open)

    def heard(self, cmd: str, _conn) -> None:
        self.sent.append(cmd)
        if self.gate is not None and self.gate[0] in cmd:
            (_text, pause), self.gate = self.gate, None
            self._held = pause
            pause()

    def open(self, *_a, **_k):
        self.opened += 1
        if self.cannot_open is not None:
            raise self.cannot_open
        self.cut = False
        return self.cls(self.profile, _Backend(self, name="MetriDeck"), sim=self.sim)

    def script(self, name: str = "python", pid: int = SCRIPT_PID, *, keep: bool = False):
        """Another program on the same instrument; one still open at the end of the test is closed then."""
        self.scripts.append(self.cls(self.profile, LocalBackend(self.engine, name=name, owns_engine=False, pid=pid,
                                                                keep_outputs_on=keep), sim=self.sim))
        return self.scripts[-1]

    def did(self, **settings) -> None:
        """Another program came, set CH1 (its state too, if `on` is given), and left."""
        with self.script() as script:
            script.apply_output("CH1", **settings)

    _held: Pause | None = None

    def hold(self, text: str) -> Pause:
        """The next command that contains `text` waits on its way to the instrument."""
        self.gate = (text, Pause())
        return self.gate[1]

    def fail(self, cmd: str, count: int = 10) -> None:
        """`cmd` does not get there."""
        self.sim.fail(cmd, when="before", exc=DsoError("no answer"), count=count)

    def disk_full(self) -> None:
        self.engine._on_state = mock.Mock(side_effect=OSError("disk full"))

    def on(self, ch: str = "CH1") -> bool:
        return self.sim.is_on(ch)

    def output(self, ch: str = "CH1"):
        return self.engine.view().output(ch)

    def settings_sent(self, ch: str = "CH1") -> list[str]:
        return [c for c in self.sent if c.startswith((f"{ch}:VOLTage ", f"{ch}:CURRent "))]

    def published(self) -> dict:
        """What the service publishes about it."""
        return {"id": self.model, "model": self.model, "port": "tcp://192.168.1.50:5025", "state": "open",
                "error": None, "identity": "x", "holder": None, "since": None, "waiting": [], "retiring": False,
                "outputs": to_wire(self.engine.view())}

    def let_go(self) -> None:
        for pause in (self._held, self.gate and self.gate[1]):
            if pause is not None:
                pause.go.set()

    def close(self) -> None:
        self.let_go()
        self.engine._on_state = None
        for script in self.scripts:
            with contextlib.suppress(Exception):
                script.close(clean=False)
        self.engine.close()


class Panel:
    """A panel (`w`), and the person in front of it. What they do is done when a method here returns, except for
    `click(..., wait=False)`. `heard`: what the panel said."""

    def __init__(self, qtbot, inst: Instrument, w: ScpiInstrumentPanel | None = None) -> None:
        self.qtbot, self.inst, self.w = qtbot, inst, w
        if w is None:
            self.w = ScpiInstrumentPanel(InstrumentConfig(inst.model, inst.model, address="tcp://192.168.1.50:5025"))
            qtbot.addWidget(self.w)
        self.heard: list[str] = []
        self.w.message.connect(self.heard.append)

    def settle(self) -> None:
        self.qtbot.waitUntil(lambda: not self.w.saves_pending(), timeout=5000)

    def close(self) -> None:
        self.inst.let_go()
        self.w.shutdown()
        assert QThreadPool.globalInstance().waitForDone(10_000) and urgent_pool().waitForDone(10_000)

    # ---- what the person does ------------------------------------------------------------------------------
    def read(self, ch: str | None = None) -> None:
        self.w.request_load_read() if self.inst.cls is LoadDriver else self.w.request_psu_read(ch)
        self.settle()

    def switch(self, on: bool, ch: str = "CH1") -> None:
        self.w.request_psu_output(ch, on)
        self.settle()

    def turn_on(self, ch: str = "CH1") -> None:
        self.read()
        self.switch(True, ch)

    def button(self, name: str, ch: str = "CH1"):
        if name in ("safe_state", "rearm"):
            return getattr(self.w, f"{name}_button")
        if self.inst.cls is LoadDriver:
            return {"toggle": self.w._load_toggle_btn, "off": self.w._load_off_btn}[name]
        return self.w._psu_controls[ch][name]

    def click(self, name: str, ch: str = "CH1", *, wait: bool = True) -> None:
        self.button(name, ch).click()
        if wait:
            self.settle()

    def box(self, name: str, ch: str = "CH1"):
        return self.w._psu_controls[ch][{"v": "v_spin", "i": "i_spin"}[name]]

    def safe_state(self) -> None:
        self.w.request_safe_state()
        self.settle()

    def override(self) -> None:
        self.w.override()
        self.settle()

    def assess(self) -> None:
        self.w.assess()
        self.settle()

    # ---- what the service does -----------------------------------------------------------------------------
    def publish(self, public: dict | None = None) -> None:
        """The service publishes `public` (what is true now, if not given)."""
        self.w.set_status(self.inst.published() if public is None else public, os.getpid())

    def held_view(self, monkeypatch, *, taken: bool) -> Pause:
        """The panel's next own look has seen something and stops there: before the panel has `taken` it, or after
        that and before the panel shows it."""
        pause, real = Pause(), self.w._adopt

        def adopt(*args, **kwargs):
            if not taken:
                pause()
            result = real(*args, **kwargs)
            if taken:
                pause()
            return result
        monkeypatch.setattr(self.w, "_adopt", adopt)
        self.w._read_everything()
        assert pause.inside.wait(5)
        return pause

    # ---- what it shows -------------------------------------------------------------------------------------
    def state(self, ch: str = "CH1") -> str:
        return self.w._load_state_label.text() if self.inst.cls is LoadDriver else \
            self.w._psu_controls[ch]["state"].text()

    @property
    def left_on(self) -> list[str]:
        return self.w.outputs_left_on()

    def may_be_on(self, ch: str = "CH1") -> bool:
        return self.state(ch) != "OFF" and any(item.startswith(ch) for item in self.left_on)

    def said(self, *words: str) -> bool:
        """One message says all of `words`."""
        return any(all(word in m for word in words) for m in self.heard)

    def offers(self, name: str, ch: str = "CH1") -> bool:
        return self.button(name, ch).isVisibleTo(self.w)
