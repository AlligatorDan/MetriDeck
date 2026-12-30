"""FlukeWorker: one Fluke panel's meter, on its own QThread.

The service is the in-process one of the service tests: `rig` serves a real `fluke123` slot behind a simulated
meter on a "COM port", with real locks and real transactions, and a gate stands in front of a reply where a
test needs one. Nothing here opens a serial port or a service process, and every wait is bounded."""
from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QObject, Signal, Slot  # noqa: E402

from metrideck.desk.fluke_worker import FlukeWorker  # noqa: E402
from metrideck.desk.worker import Cancelled, ScopeWorker  # noqa: E402
from metrideck.errors import DsoError, FlukeRejected, Preempted, ServiceGone  # noqa: E402
from metrideck.fake import FakeTransport  # noqa: E402
from metrideck.instruments.fluke import Fluke123, sim190, sim199c  # noqa: E402
from metrideck.instruments.fluke.codec import build_setup, edit_setup, parse_setup  # noqa: E402
from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter  # noqa: E402
from metrideck.instruments.fluke.setup_map_199c import AUTO_BLOCKER_MESSAGE  # noqa: E402
from metrideck.instruments.registry import HANTEK, InstrumentConfig, instruments_path  # noqa: E402
from metrideck.service.endpoint import read_endpoint, service_dir  # noqa: E402
from metrideck.waveform import Capture  # noqa: E402

from service import test_slots  # noqa: E402
from service.conftest import wait_until  # noqa: E402
from service.test_fluke_client import StubService  # noqa: E402

rig, no_link_pauses = test_slots.rig, test_slots.no_link_pauses       # its bench; autouse: no link pauses
remote = test_slots.remote
FLUKE, FLUKE2 = test_slots.FLUKE, test_slots.FLUKE2

METERS = {"fluke123": "COM6", "fluke123-2": "COM7"}                    # as `rig` has its slots
SIGNALS = ("busy", "writing", "failed", "identity", "settings", "setup_block", "readings", "reading_info",
           "readings_paused", "readings_stale", "readings_failed", "settings_paused", "clock", "captured", "capture_skipped", "capture_failed",
           "screenshot_saved", "setup_saved", "done", "released", "trend_log_saved", "trend_log_notice",
           "writable", "settings_written", "settings_write_failed", "write_blocked", "auto_left",
           "reading_config_failed")
FLUKE190_CONFIG = InstrumentConfig("fluke190", "fluke190", "FAKE190")
FLUKE199C_CONFIG = InstrumentConfig("fluke199c", "fluke199c", "COM9")

# The manual 199C setup the writable tests write to (AUTO off, node 115 = 0x00): the sim's default scope
# setup has AUTO on and would be refused by the write blocker.
MANUAL_199C_RAW = bytes.fromhex(
    json.loads((Path(__file__).parent.parent / "fluke" / "fixtures" / "199c" /
                "01_Aprobe00_backup.fluke-setup.json").read_text(encoding="utf-8"))["raw_hex"])


def meter_199c(raw_setup: bytes | None = None) -> FlukeScopeMeter:
    """A real `FlukeScopeMeter` on a simulated 199C, driven directly: the worker's `connect` just hands it over."""
    link = sim199c.fake_link(mode="scope")
    if raw_setup is not None:
        link._port.setup = raw_setup
    return FlukeScopeMeter(link)


@pytest.fixture(autouse=True)
def _own_service_dir(tmp_path, monkeypatch):
    """Never the owner's running service: the endpoint file of these tests lives in this test's folder."""
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path))


@pytest.fixture(autouse=True)
def _registry_is_the_bench(_own_service_dir, tmp_path, monkeypatch):
    """The instrument list a worker reads for the port of its meter: the same meters as the test service's."""
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    instruments_path().write_text(json.dumps(
        {"format": 1, "instruments": [{"id": ident, "model": "fluke123", "port": port}
                                      for ident, port in METERS.items()]}), encoding="utf-8")


class Driver(QObject):
    """Queued calls into the worker thread, the way the panel makes them."""

    refresh = Signal()
    read_setup = Signal()
    capture = Signal(str, bool, object, object)
    run_action = Signal(str)
    store_setup = Signal(int)
    recall_setup = Signal(int)
    save_setup = Signal(str)
    load_setup = Signal(str)
    save_screenshot = Signal(str)
    save_trend_log = Signal(str, str)
    sync_clock = Signal()
    ask_release = Signal()
    override = Signal()
    poll_readings = Signal(float)
    stop_polling = Signal()
    set_keypad = Signal(bool)
    set_settings = Signal(dict, int)
    configure_reading = Signal(str, str, str)

    def __init__(self, w: FlukeWorker):
        super().__init__()
        for name in ("refresh", "read_setup", "run_action", "store_setup", "recall_setup", "save_setup",
                     "load_setup", "save_screenshot", "save_trend_log", "sync_clock", "ask_release",
                     "override", "poll_readings", "stop_polling", "set_keypad", "set_settings",
                     "configure_reading"):
            getattr(self, name).connect(getattr(w, name))
        self.capture.connect(w.capture)


class Recorder(QObject):
    """Everything the worker emits, in order, as (signal, arguments)."""

    def __init__(self, w: FlukeWorker):
        super().__init__()
        self.events: list[tuple[str, tuple]] = []
        for name in SIGNALS:
            if hasattr(w, name):                 # a signal this worker has: one it lacks is a missing feature, not a setup error
                getattr(w, name).connect(getattr(self, f"_on_{name}"))

    def args(self, name: str) -> list[tuple]:
        return [arguments for signal, arguments in self.events if signal == name]

    def fired(self, name: str) -> bool:
        return any(signal == name for signal, _ in self.events)

    @Slot(bool)
    def _on_busy(self, v): self.events.append(("busy", (v,)))
    @Slot(bool)
    def _on_writing(self, v): self.events.append(("writing", (v,)))
    @Slot(str, str)
    def _on_reading_config_failed(self, slot, why): self.events.append(("reading_config_failed", (slot, why)))
    @Slot(str)
    def _on_failed(self, v): self.events.append(("failed", (v,)))
    @Slot(str)
    def _on_identity(self, v): self.events.append(("identity", (v,)))
    @Slot(dict)
    def _on_settings(self, v): self.events.append(("settings", (v,)))
    @Slot(object)
    def _on_setup_block(self, v): self.events.append(("setup_block", (v,)))
    @Slot(dict)
    def _on_readings(self, v): self.events.append(("readings", (v,)))
    def _on_reading_info(self, v): self.events.append(("reading_info", (v,)))
    def _on_readings_paused(self, v): self.events.append(("readings_paused", (v,)))
    @Slot()
    def _on_readings_failed(self): self.events.append(("readings_failed", ()))
    @Slot(str)
    def _on_readings_stale(self, v): self.events.append(("readings_stale", (v,)))
    def _on_settings_paused(self, v): self.events.append(("settings_paused", (v,)))
    @Slot(object)
    def _on_clock(self, v): self.events.append(("clock", (v,)))
    @Slot(object, dict, object)
    def _on_captured(self, a, b, c): self.events.append(("captured", (a, b, c)))
    @Slot(object, str)
    def _on_capture_skipped(self, a, b): self.events.append(("capture_skipped", (a, b)))
    @Slot(object, str)
    def _on_capture_failed(self, a, b): self.events.append(("capture_failed", (a, b)))
    @Slot(str)
    def _on_screenshot_saved(self, v): self.events.append(("screenshot_saved", (v,)))
    @Slot(str)
    def _on_setup_saved(self, v): self.events.append(("setup_saved", (v,)))
    @Slot(str)
    def _on_done(self, v): self.events.append(("done", (v,)))
    @Slot()
    def _on_released(self): self.events.append(("released", ()))
    @Slot(str)
    def _on_trend_log_saved(self, v): self.events.append(("trend_log_saved", (v,)))
    @Slot(str)
    def _on_trend_log_notice(self, v): self.events.append(("trend_log_notice", (v,)))
    @Slot(dict)
    def _on_writable(self, v): self.events.append(("writable", (v,)))
    @Slot(dict, str, int)
    def _on_settings_written(self, v, path, wid): self.events.append(("settings_written", (v, path, wid)))
    @Slot(str, int)
    def _on_settings_write_failed(self, v, wid, mismatch):
        self.events.append(("settings_write_failed", (v, wid)))
        if mismatch is not None:
            self.events.append(("write_mismatch", (mismatch, wid)))
    @Slot(str)
    def _on_write_blocked(self, v): self.events.append(("write_blocked", (v,)))
    @Slot(int)
    def _on_auto_left(self, v): self.events.append(("auto_left", (v,)))


class StubMeter:
    """A meter that only records what was asked of it. `refuse_once` empties into the next capture."""

    def __init__(self):
        self.calls: list[str] = []
        self.refuse_once: list[Exception] = []

    identity = property(lambda self: "FLUKE 123;V02.04")

    def hold(self, wait_s: float | None = None):
        """A meter of its own: there is nobody to take turns with."""
        self.calls.append(f"hold {wait_s}")
        return contextlib.nullcontext()

    def settings(self) -> dict:
        self.calls.append("settings")
        return {"Input": "A DC coupled"}

    def settings_from(self, block) -> dict:
        """The settings decoded from a setup block already read (ruling R7-4): no new traffic."""
        self.calls.append("settings_from")
        return {"Input": "A DC coupled"}

    def writable_settings(self, block=None) -> dict:
        self.calls.append("writable_settings")
        return {}

    def write_blocker(self, block=None) -> str | None:
        self.calls.append("write_blocker")
        return None

    def set_settings(self, changes, backup_dir=None):
        self.calls.append(f"set_settings {dict(changes)}")
        raise AssertionError("no meter was asked to write these settings")

    reads_slots = False                  # named by input, as a 123 is

    def readings(self) -> dict:
        self.calls.append("readings")
        return {"A.main": 1.0, "A.sub": None}

    def trend_active(self) -> bool:
        self.calls.append("trend_active")
        return True

    def setup(self):
        self.calls.append("setup")
        return "SETUP-BLOCK"

    def capture(self, channels: str = "A", *, minmax: bool = False):
        self.calls.append(f"capture {channels} minmax={minmax}")
        if self.refuse_once:
            raise self.refuse_once.pop(0)
        return Capture({}, True, None), {"Instrument": "Fluke 123"}

    def auto_set(self) -> None:
        self.calls.append("auto_set")

    def arm(self) -> None:
        self.calls.append("arm")

    def store_setup(self, register: int) -> None:
        self.calls.append(f"store_setup {register}")

    def recall_setup(self, register: int) -> None:
        self.calls.append(f"recall_setup {register}")

    def save_setup(self, path):
        self.calls.append(f"save_setup {path}")
        return f"{path}.fluke-setup.json"

    def load_setup(self, path) -> None:
        self.calls.append(f"load_setup {path}")

    def save_screenshot(self, path):
        self.calls.append(f"save_screenshot {path}")
        return f"{path}.png"

    def sync_clock(self):
        self.calls.append("sync_clock")
        return datetime(2026, 11, 1, 12, 0, 0)

    def clock(self):
        self.calls.append("clock")
        return datetime(2026, 11, 18, 9, 30, 0)

    def keypad(self, locked: bool) -> None:
        self.calls.append(f"keypad {locked}")

    def power_off(self) -> None:
        self.calls.append("power_off")

    def abort(self) -> None:
        self.calls.append("abort")

    def close(self) -> None:
        self.calls.append("close")


class GatedCaptureMeter(StubMeter):
    """Its capture waits for the test, so it answers only after `shutdown()` has already begun - which is
    what a 20 s screen transfer or a deep capture does when the window closes."""

    def __init__(self):
        super().__init__()
        self.in_capture = threading.Event()
        self.gate = threading.Event()

    def capture(self, channels: str = "A", *, minmax: bool = False):
        self.in_capture.set()
        self.gate.wait(10)
        return super().capture(channels, minmax=minmax)


class CutReleaseMeter(StubMeter):
    """`override()`/`release()` like a service link, and its `release()` waits for the meter the way a real
    one waits for the service. Only `abort()` - what `shutdown()` calls - cuts that wait short."""

    def __init__(self):
        super().__init__()
        self.releasing = threading.Event()
        self._cut = threading.Event()

    def override(self) -> None:
        self.calls.append("override")

    def release(self) -> None:
        self.calls.append("release")
        self.releasing.set()
        assert self._cut.wait(10), "nothing ever cut the connection"
        raise ConnectionError("the connection was cut while the meter was being released")

    def abort(self) -> None:
        self.calls.append("abort")
        self._cut.set()


@pytest.fixture
def workers():
    """`workers(instrument_id, **kw)` starts a FlukeWorker; every one is shut down and joined at teardown."""
    started = []

    def make(instrument_id: str = "fluke123", **kw) -> FlukeWorker:
        worker = FlukeWorker(instrument_id, **kw).start()
        started.append(worker)
        return worker

    yield make
    for worker in started:
        worker.shutdown(5.0)
    leaked = [worker for worker in started if not worker.qthread.isFinished()]
    assert not leaked, f"{len(leaked)} FlukeWorker thread(s) still running after the test"


def until(qtbot, pred, timeout: int = 5000) -> None:
    """qtbot.waitUntil for predicates that return any truthy value."""
    qtbot.waitUntil(lambda: bool(pred()), timeout=timeout)


# ---- what a worker knows about its meter before it connects --------------------------------------

def test_an_id_with_a_port_needs_no_instrument_list(qtbot):
    """`FlukeWorker(id, port=...)` keeps the port it was handed and asks nothing of the instrument list or
    of a service - this is how a meter named on the command line is opened. (At ef9464e the port was set
    only on the lookup path, so this constructor died on an unbound local.)"""
    worker = FlukeWorker("fluke123-x", port="COM9")
    assert worker.config == InstrumentConfig("fluke123-x", "fluke123", "COM9")
    assert worker._expect_port == "COM9"


def test_an_id_neither_the_list_nor_a_service_has_still_builds(qtbot):
    """Neither the instrument list nor a running service knows this id: the worker still builds, with no
    port and the 123 as its model, and leaves the refusal to say in its own words."""
    worker = FlukeWorker("nosuchmeter")
    assert worker.config == InstrumentConfig("nosuchmeter", "fluke123", None)
    assert worker._expect_port is None


# ---- what it connects to ----------------------------------------------------------------------

def test_worker_connects_for_its_own_meter(qtbot, workers):
    """`kind="gui"`, `share=True`, `name="MetriDeck"`, and the port the registry has for that instrument
    (G1), so a GUI command can never reach another meter. A cancelled connect is one the worker is closing."""
    seen = {}

    def connect(instrument, **kw):
        seen.update(kw, instrument=instrument)
        return Fluke123.open(None, fake=True)

    worker = workers("fluke123", connect=connect)
    rec, drv = Recorder(worker), Driver(worker)
    drv.refresh.emit()
    until(qtbot, lambda: rec.args("done") or rec.args("failed"), timeout=10000)
    assert seen["instrument"] == "fluke123" and seen["expect_port"] == "COM6"
    assert (seen["kind"], seen["share"], seen["name"]) == ("gui", True, "MetriDeck")
    assert seen["cancel"].is_set() is False
    assert callable(seen["on_socket"]) and callable(seen["on_wait"])
    assert rec.args("identity")[0][0].startswith("FLUKE 123")
    assert rec.args("settings") and rec.args("readings")
    (clock,) = rec.args("clock")[0]                   # a refresh reads the clock the panel shows, too
    assert isinstance(clock, datetime)
    assert rec.args("failed") == []


def test_worker_refresh_reads_the_meter_clock(qtbot, workers):
    """A refresh reads the clock too: it is what the panel's clock label and its "Sync meter clock" bar
    show, so without it a meter that answers perfectly still says "not read yet"."""
    meter = StubMeter()
    worker = workers(connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    drv.refresh.emit()
    until(qtbot, lambda: rec.args("done"), timeout=10000)
    assert meter.calls == ["setup", "settings_from", "writable_settings", "write_blocker",
                           "readings", "clock"]  # identity is answered by the hello, not asked; one setup read (R7-4)
    assert rec.args("clock") == [(datetime(2026, 11, 18, 9, 30, 0),)]
    assert rec.args("failed") == []


def test_a_190s_refresh_probes_trendplot_on_the_meters_own_terms(qtbot, workers):
    """Review I1: a model with no decodable setup is not asked for one - it is asked whether its TrendPlot is
    running, through the meter's own probe - and the answer comes out as a `trend` signal the panel can
    enable "Download recording" from. Readings and the clock still come as they did."""
    meter = StubMeter()
    config = InstrumentConfig("fluke190", "fluke190", "FAKE190")
    worker = workers(config, connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    seen: list[bool] = []
    worker.trend.connect(seen.append)                            # AttributeError until the worker has it
    drv.refresh.emit()
    until(qtbot, lambda: rec.args("done"), timeout=10000)
    assert meter.calls == ["trend_active", "readings", "clock"]  # no `settings`: a Series II refuses that
    assert seen == [True]
    assert rec.args("settings") == []
    assert rec.args("failed") == []


def test_a_190_trendplot_probe_the_meter_refuses_does_not_end_its_refresh(qtbot, workers):
    """A probe the meter refuses or garbles says nothing about TrendPlot: the offer to download goes (an
    earlier yes can no longer be trusted), and the readings and clock still come, as they would have."""
    from metrideck.errors import ProtocolError

    class RefusingProbe(StubMeter):
        def trend_active(self) -> bool:
            self.calls.append("trend_active")
            raise ProtocolError("the meter refused QW 11's administration")

    meter = RefusingProbe()
    config = InstrumentConfig("fluke190", "fluke190", "FAKE190")
    worker = workers(config, connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    seen: list[bool] = []
    worker.trend.connect(seen.append)
    drv.refresh.emit()
    until(qtbot, lambda: rec.args("done"), timeout=10000)
    assert meter.calls == ["trend_active", "readings", "clock"]
    assert seen == [False]
    assert rec.args("readings") and rec.args("clock")
    assert rec.args("failed") == []


def test_a_123s_refresh_never_probes_trendplot(qtbot, workers):
    """The 123's Refresh is byte-for-byte its old traffic: its decoded settings say whether a TrendPlot is
    running, so the worker never asks `trend_active` and never emits a `trend` signal for it."""
    meter = StubMeter()
    worker = workers("fluke123", connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    drv.refresh.emit()
    until(qtbot, lambda: rec.args("done"), timeout=10000)
    assert meter.calls == ["setup", "settings_from", "writable_settings", "write_blocker",
                           "readings", "clock"]  # one setup snapshot answers settings and the form alike (R7-4)
    assert "trend_active" not in meter.calls
    assert rec.args("settings")


def test_worker_never_asks_for_another_meter(qtbot, rig, workers):
    """The second meter of the service stays untouched while the first one's worker works."""
    worker = workers("fluke123-2")
    rec, drv = Recorder(worker), Driver(worker)
    drv.refresh.emit()
    until(qtbot, lambda: rec.args("done") or rec.args("failed"), timeout=10000)
    assert rig.port.opens == 0 and rig.port.log == []          # fluke123 on COM6 never spoke
    assert rig.port2.opens == 1 and rig.port2.log[0] == "ID"   # fluke123-2 on COM7 did


# ---- captures ---------------------------------------------------------------------------------

def test_worker_capture_emits_captured(qtbot, workers):
    meter = Fluke123.open(None, fake=True)
    worker = workers(connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    tag = object()
    with qtbot.waitSignal(worker.captured, timeout=10000) as blocker:
        drv.capture.emit("AB", False, tag, None)
    capture, settings, got_tag = blocker.args
    assert got_tag is tag
    assert sorted(capture.traces) == [1, 2]
    assert settings["Channel 1 label"] == "A" and settings["Channel 2 label"] == "B"
    assert rec.args("capture_skipped") == [] and rec.args("failed") == []
    until(qtbot, lambda: len(rec.args("busy")) == 2)          # the job is over, the panel may act again
    assert rec.args("busy") == [(True,), (False,)]
    assert rec.fired("done")


def test_worker_hold_wait_skips_without_running(qtbot, rig, workers):
    """The meter is held by another program: after `hold_wait_s` the request is skipped, and the holder
    letting go later must not start it after all."""
    holder = rig.fluke("A", share=False)
    worker = workers()
    rec, drv = Recorder(worker), Driver(worker)
    tag = object()
    started = time.monotonic()
    drv.capture.emit("A", False, tag, 0.5)
    until(qtbot, lambda: rec.args("capture_skipped"), timeout=8000)
    taken = time.monotonic() - started
    assert 0.4 < taken < 3.0
    (got_tag, reason), = rec.args("capture_skipped")
    assert got_tag is tag and "A" in reason
    assert rec.args("captured") == [] and rec.args("failed") == []
    holder.close()
    qtbot.wait(800)                                    # longer than the wait it gave up after
    assert rec.args("captured") == []
    assert rec.args("capture_skipped") == [(tag, reason)]


def test_cold_worker_hold_wait_bounded(qtbot, rig, workers):
    """The same with a worker that has never connected: connecting reads nothing from the meter, so the
    whole request is over in about `hold_wait_s` and the meter was never opened."""
    holder = rig.fluke("A", share=False)
    worker = workers()
    rec, drv = Recorder(worker), Driver(worker)
    started = time.monotonic()
    drv.capture.emit("A", False, object(), 0.5)
    until(qtbot, lambda: rec.args("capture_skipped"), timeout=8000)
    assert time.monotonic() - started < 2.5
    assert rig.port.opens == 0 and rig.port.log == []
    assert rec.args("captured") == [] and rec.args("failed") == []
    holder.close()


# ---- failures, restarts and the actions the panel offers ---------------------------------------

def test_worker_failure_does_not_stop_thread(qtbot, workers):
    meter = StubMeter()
    meter.refuse_once = [FlukeRejected("QW 11", 2, 0, "execution error")]
    worker = workers(connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    drv.capture.emit("A", False, object(), None)
    until(qtbot, lambda: rec.args("failed"), timeout=5000)
    assert "QW 11" in rec.args("failed")[0][0]
    assert worker.qthread.isRunning()
    until(qtbot, lambda: rec.args("busy") and rec.args("busy")[-1] == (False,))     # busy(False) follows failed
    drv.capture.emit("A", False, object(), None)
    until(qtbot, lambda: rec.args("captured"), timeout=5000)
    assert len(rec.args("failed")) == 1
    assert meter.calls[-1] == "capture A minmax=False"


def test_worker_refusal_carries_the_capture_tag(qtbot, workers):
    """A capture the meter refuses is answered to *that* request: a Capture all cannot wait on a bare
    `failed`, which could be anything else the meter was doing. The panel still hears about it normally."""
    meter = StubMeter()
    meter.refuse_once = [FlukeRejected("QW 11", 2, 0, "execution error")]
    worker = workers(connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    tag = ("fluke123", "0f2c1a5b")
    drv.capture.emit("AB", False, tag, 5.0)
    until(qtbot, lambda: rec.args("capture_failed"), timeout=5000)
    (got_tag, why), = rec.args("capture_failed")
    assert got_tag is tag and "QW 11" in why
    assert rec.args("captured") == [] and rec.args("capture_skipped") == []
    assert rec.args("failed"), "the meter's refusal is still reported the way the panel shows it"
    assert worker.qthread.isRunning()


def test_worker_answers_a_capture_its_meter_cannot_be_reached_for(qtbot, workers):
    """Connecting is part of the capture, and a connection failure that repeats an outage already reported is
    not said twice: the tagged request still has to be answered, or whoever asked it waits forever."""
    def gone(*_args, **_kwargs):
        raise DsoError("lost connection to the scope service")

    worker = workers("fluke123", connect=gone)
    rec, drv = Recorder(worker), Driver(worker)
    drv.refresh.emit()
    until(qtbot, lambda: rec.args("failed"), timeout=5000)       # the outage, reported once
    tag = ("fluke123", "0f2c1a5b")
    drv.capture.emit("AB", False, tag, 5.0)
    until(qtbot, lambda: rec.args("capture_failed"), timeout=5000)
    (got_tag, why), = rec.args("capture_failed")
    assert got_tag is tag and "scope service" in why
    assert rec.args("captured") == [] and rec.args("capture_skipped") == []
    assert len(rec.args("failed")) == 1, "the same outage was reported to the panel twice"
    assert worker.qthread.isRunning()


def test_worker_reconnects_after_service_restart(qtbot, rig, make_service, workers):
    """A service that comes back under the same endpoint: the next call connects again, by itself."""
    worker = workers()
    rec, drv = Recorder(worker), Driver(worker)
    drv.refresh.emit()
    until(qtbot, lambda: rec.args("done") or rec.args("failed"), timeout=10000)
    rig.service.stop()
    # both services live in this process, so the old one removes its endpoint file a moment later: wait for
    # that, or the new service's file is the one it removes
    wait_until(lambda: read_endpoint(service_dir()) is None, timeout=10)
    drv.refresh.emit()
    until(qtbot, lambda: rec.args("failed"), timeout=10000)
    (why,), = rec.args("failed")
    assert "service" in why                 # the service went away: nothing we asked was wrong
    make_service(lambda resource, ms: FakeTransport(), instruments=[HANTEK, FLUKE, FLUKE2],
                 open_fluke_link=rig.bench.open)
    drv.refresh.emit()
    until(qtbot, lambda: len(rec.args("done")) == 2, timeout=15000)   # the whole refresh, not only its first read
    assert worker.qthread.isRunning() and len(rec.args("failed")) == 1
    assert len(rec.args("settings")) == 2 and len(rec.args("readings")) == 2   # the meter was read again


def test_worker_runs_the_panel_actions(qtbot, workers, tmp_path):
    """Each slot runs on the worker thread and answers with its own signal."""
    meter = StubMeter()
    worker = workers(connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    drv.read_setup.emit()
    drv.run_action.emit("auto_set")
    drv.run_action.emit("arm")
    drv.store_setup.emit(3)
    drv.recall_setup.emit(4)
    drv.save_setup.emit(str(tmp_path / "bench"))
    drv.load_setup.emit(str(tmp_path / "bench.fluke-setup.json"))
    drv.save_screenshot.emit(str(tmp_path / "screen"))
    drv.sync_clock.emit()
    until(qtbot, lambda: len(rec.args("done")) >= 9, timeout=10000)
    assert rec.args("setup_block") == [("SETUP-BLOCK",)]
    assert rec.args("setup_saved") == [(str(tmp_path / "bench") + ".fluke-setup.json",)]
    assert rec.args("screenshot_saved") == [(str(tmp_path / "screen") + ".png",)]
    assert rec.args("clock") == [(datetime(2026, 11, 18, 9, 30, 0),)]
    assert meter.calls == ["setup", "auto_set", "arm", "store_setup 3", "recall_setup 4",
                           f"save_setup {tmp_path / 'bench'}", f"load_setup {tmp_path / 'bench.fluke-setup.json'}",
                           f"save_screenshot {tmp_path / 'screen'}", "sync_clock", "clock"]
    assert rec.args("failed") == []

    drv.run_action.emit("close")                       # not an action the panel may ask for
    until(qtbot, lambda: len(rec.args("failed")) == 1, timeout=5000)
    assert "close" in rec.args("failed")[0][0]
    assert meter.calls[-1] == "clock"


def test_worker_saves_a_trendplot_recording_as_a_log(qtbot, workers, tmp_path, monkeypatch):
    """"Download recording": the worker downloads the meter's TrendPlot and saves it as a log in the folder
    it is given, then says where it went - so the Library can list it - and passes on what the meter's clock
    has to say about the times."""
    from metrideck.desk import fluke_worker as fw

    meter = StubMeter()
    worker = workers(connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    out = tmp_path / "logs"
    seen: dict = {}

    def fake_save(m, channels, folder, **kw):
        seen.update(meter=m, channels=channels, folder=folder, notice=callable(kw.get("on_notice")))
        kw["on_notice"]("the meter clock is off by 3 minutes; times are the meter's")
        return out / "2026-11-18_093000_TrendPlot.csv"

    monkeypatch.setattr(fw, "save_trend_log", fake_save)
    drv.save_trend_log.emit("AB", str(out))
    until(qtbot, lambda: rec.args("trend_log_saved"), timeout=10000)
    assert seen["meter"] is meter and seen["channels"] == "AB" and seen["folder"] == out
    assert seen["notice"], "the download was asked for without a way to report the meter's clock"
    assert rec.args("trend_log_saved") == [(str(out / "2026-11-18_093000_TrendPlot.csv"),)]
    assert "meter clock is off" in rec.args("trend_log_notice")[0][0]
    assert rec.args("done") == [("save_trend_log",)]
    assert rec.args("failed") == []


def test_worker_records_a_trendplot_log_under_its_own_meter(qtbot, workers, tmp_path, monkeypatch):
    """The panel's "Download recording" writes a log, and a log names the meter it came from: a worker bound
    to `fluke123-2` may not write a log that says `fluke123`, because that is a meter on another port."""
    from metrideck.desk import fluke_worker as fw

    meter = StubMeter()
    worker = workers("fluke123-2", connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    out = tmp_path / "logs"
    seen: dict = {}

    def fake_save(m, channels, folder, **kw):
        seen.update(kw)
        return out / "2026-11-18_093000_TrendPlot.csv"

    monkeypatch.setattr(fw, "save_trend_log", fake_save)
    drv.save_trend_log.emit("AB", str(out))
    until(qtbot, lambda: rec.args("trend_log_saved"), timeout=10000)

    assert seen["instrument"] == "fluke123-2", "the log was written under another meter's name"
    assert callable(seen["on_notice"])
    assert rec.args("failed") == []


def test_worker_says_when_the_meter_has_no_recording(qtbot, workers, tmp_path, monkeypatch):
    """A meter that has nothing to give (TrendPlot off) is a failure the panel hears, and no log is claimed."""
    from metrideck.desk import fluke_worker as fw

    meter = StubMeter()
    worker = workers(connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)

    def refuse(m, channels, folder, **kw):
        raise FlukeRejected("TR", 1, 258, "the meter has no TrendPlot recording")

    monkeypatch.setattr(fw, "save_trend_log", refuse)
    drv.save_trend_log.emit("A", str(tmp_path / "logs"))
    until(qtbot, lambda: rec.args("failed"), timeout=10000)
    assert "TrendPlot" in rec.args("failed")[0][0]
    assert rec.args("trend_log_saved") == []


def test_poll_readings_repeats_until_stopped(qtbot, workers):
    meter = StubMeter()
    worker = workers(connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    drv.poll_readings.emit(0.05)
    until(qtbot, lambda: len(rec.args("readings")) >= 3, timeout=5000)
    drv.stop_polling.emit()
    # `stop_polling` is only queued: a job after it means the worker has handled it and delivered everything
    # before it, so the count taken below cannot still grow out of a poll that was already on its way
    drv.read_setup.emit()
    until(qtbot, lambda: rec.args("done"), timeout=10000)
    n = len(rec.args("readings"))
    qtbot.wait(400)
    assert len(rec.args("readings")) == n
    assert rec.args("failed") == []
    assert rec.args("busy") == [(True,), (False,)]            # only that job spoke: polling never says "busy"


# ---- a slot meter's readings: what each slot holds, and what it reads in ----------------------------------

def test_slot_meter_emits_sources(qtbot, workers):
    """A 190 Series II names its readings by display slot, so the worker reads them with their sources and units
    (`readings_with_sources`): what each slot holds is said before the values, and the values come as before."""
    meter = FlukeScopeMeter(sim190.fake_link(model="fluke190", mode="scope"))
    worker = workers(FLUKE190_CONFIG, connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    drv.refresh.emit()
    until(qtbot, lambda: rec.args("readings") or rec.args("failed"), timeout=20000)
    assert rec.args("failed") == []
    info = rec.args("reading_info")[0][0]
    assert info["R1"][0] == "A"
    assert set(rec.args("readings")[0][0]) <= set(info) | {"R1", "R2", "R3", "R4"}


def test_199c_recording_reads_no_sources(qtbot, workers):
    """A 199C whose TrendPlot records: the readings wait, and nothing is sent that would end the recording. No
    source is read either (`reading_info` is not emitted), and the simulated meter's recording goes on."""
    link = sim199c.fake_link(mode="trend")
    port = link._port
    meter = FlukeScopeMeter(link)
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    mark = len(port.log)
    drv.refresh.emit()
    until(qtbot, lambda: rec.args("done") or rec.args("failed"), timeout=20000)
    assert rec.args("failed") == []
    assert rec.args("readings_paused")
    assert rec.args("reading_info") == [] and rec.args("readings") == []
    sent = [line.split(" ")[0] for line in port.log[mark:]]
    assert not [command for command in sent if command in ("QM", "QW")], sent
    assert port.recording and port.stopped_by is None


def test_refresh_reports_display_change(qtbot, workers):
    """A 199C whose display moves twice while a Refresh reads it: the worker says the display changed (not a generic
    error), keeps the readings it already emitted, and the Refresh still reads the clock."""
    link = sim199c.fake_link(mode="scope", table_changes=0)
    port = link._port
    meter = FlukeScopeMeter(link)
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    drv.refresh.emit()
    until(qtbot, lambda: len(rec.args("done")) >= 1, timeout=20000)
    assert len(rec.args("readings")) == 1 and rec.args("readings_stale") == []
    port.table_changes, port._table_queries = 3, 0           # from now on the meter moves its displays mid-read
    drv.refresh.emit()
    until(qtbot, lambda: len(rec.args("done")) >= 2 or rec.args("failed"), timeout=20000)
    assert rec.args("failed") == []
    assert rec.args("readings_stale") == [("The meter's display changed during the read; Refresh again",)]
    assert len(rec.args("readings")) == 1                    # nothing new: the earlier values stay on the panel
    assert len(rec.args("clock")) == 2                       # and the Refresh went on to the clock


def test_malformed_123_reading_still_errors(qtbot, workers):
    """A 123's malformed reading is a `ProtocolError` that is not a display change: it fails the Refresh, and no
    reading is emitted that would show old values under a fresh read time."""
    from metrideck.errors import ProtocolError

    class Malformed(StubMeter):
        def readings(self):
            self.calls.append("readings")
            raise ProtocolError("Fluke returned an unreadable reading 'x'")

    worker = workers(InstrumentConfig("fluke123", "fluke123", "FAKE123"), connect=lambda *a, **kw: Malformed())
    rec, drv = Recorder(worker), Driver(worker)
    drv.refresh.emit()
    until(qtbot, lambda: rec.args("failed"), timeout=10000)
    assert "unreadable reading" in rec.args("failed")[0][0]
    assert rec.args("readings") == [] and rec.args("readings_stale") == []


# ---- writing settings from the panel (Task 7b) -------------------------------------------------------

def test_refresh_of_a_199c_says_what_it_can_write(qtbot, workers, tmp_path):
    """A Refresh of a model with a writable table answers the panel's form: `writable` with each setting's
    current picking choices, and `write_blocked` with "" while AUTO is off. The 199C's choices come from its
    live setup, not from a table frozen anywhere."""
    meter = meter_199c(MANUAL_199C_RAW)
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    drv.refresh.emit()
    until(qtbot, lambda: rec.args("done") or rec.args("failed"), timeout=20000)
    assert rec.args("failed") == []
    (choices,), = rec.args("writable")
    # a dict crossing a signal arrives as a sorted QVariantMap, so compare the names, not their order
    assert sorted(choices) == ["A coupling", "A position", "A probe", "A range", "Acquisition", "B", "B coupling",
                               "B position",
                               "B probe", "B range", "Timebase", "Trigger level", "Trigger mode",
                               "Trigger position", "Trigger slope", "Trigger source"]
    assert tuple(choices["A probe"]) == ("1:1", "10:1", "20:1", "100:1", "200:1", "1000:1")
    assert rec.args("write_blocked") == [("",)]


def test_refresh_of_a_123_says_what_it_can_write(qtbot, workers):
    """A 123 has a writable table now (bench 2026-12-10..11, F5c): its Refresh answers the panel's form
    with each setting's current picking choices from its live setup, and `""` for write_blocked - the 123
    has no write blocker, so nothing extra gates a write."""
    meter = Fluke123.open(None, fake=True)
    worker = workers(connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    drv.refresh.emit()
    until(qtbot, lambda: rec.args("done") or rec.args("failed"), timeout=10000)
    assert rec.args("failed") == []
    (choices,), = rec.args("writable")
    # a dict crossing a signal arrives as a sorted QVariantMap, so compare the names, not their order
    assert sorted(choices) == ["A coupling", "A position", "A probe", "A range", "A reading",
                               "B", "B coupling", "B position", "B probe", "B range", "B reading",
                               "Timebase", "Trigger level", "Trigger mode", "Trigger slope",
                               "Trigger source"]
    assert tuple(choices["A probe"]) == ("1:1", "10:1", "20:1", "100:1", "200:1", "1000:1")
    assert rec.args("write_blocked") == [("",)]


def test_refresh_of_a_recording_199c_says_nothing_about_writing(qtbot, workers):
    """While a 199C records, the settings wait (`SETTINGS_PAUSED`), and the form's answers wait with them:
    no `QS` is sent to a recording meter, so neither `writable` nor `write_blocked` is said."""
    link = sim199c.fake_link(mode="trend")
    meter = FlukeScopeMeter(link)
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    drv.refresh.emit()
    until(qtbot, lambda: rec.args("done") or rec.args("failed"), timeout=20000)
    assert rec.args("failed") == []
    assert rec.args("writable") == [] and rec.args("write_blocked") == []


def test_refresh_of_a_199c_reads_one_setup_snapshot(qtbot, workers, tmp_path):
    """R7-4: one guarded setup() answers the whole 199C Refresh - the settings, the form's choices and the
    AUTO blocker are derived from that one block and emitted together, so they always describe the same
    setup. The meter hears the setup question once, not three times."""
    link = sim199c.fake_link(mode="scope")
    link._port.setup = MANUAL_199C_RAW
    meter = FlukeScopeMeter(link)
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    port = link._port
    mark = len(port.log)
    drv.refresh.emit()
    until(qtbot, lambda: rec.args("done") or rec.args("failed"), timeout=20000)
    assert rec.args("failed") == []
    sent = [line.split(" ")[0] for line in port.log[mark:]]
    assert sent.count("QS") == 1, sent
    (choices,), = rec.args("writable")
    assert choices and rec.args("write_blocked") == [("",)]
    assert rec.args("settings") and rec.args("settings")[0][0]


def test_auto_on_does_not_grey_the_form_through_the_worker(qtbot, workers, tmp_path):
    """I6 through the real worker and the sim: the sim's default scope setup has AUTO on, and the desk leaves
    AUTO by itself for a write (register 15, `AUTO_OFF_REGISTER_199C`), so AUTO is no refusal: every Refresh says
    `""`, AUTO on or off, together with the settings and choices of the same snapshot."""
    link = sim199c.fake_link(mode="scope")          # AUTO on
    meter = FlukeScopeMeter(link)
    assert meter.write_blocker() == AUTO_BLOCKER_MESSAGE    # the driver alone still says it
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    drv.refresh.emit()
    until(qtbot, lambda: rec.args("done") or rec.args("failed"), timeout=20000)
    assert rec.args("failed") == []
    assert rec.args("write_blocked") == [("",)]
    link._port.setup = MANUAL_199C_RAW              # AUTO off on the meter
    drv.refresh.emit()
    until(qtbot, lambda: len(rec.args("write_blocked")) == 2, timeout=20000)
    assert rec.args("write_blocked") == [("",), ("",)]
    assert rec.args("failed") == []
    assert len(rec.args("settings")) == 2 and len(rec.args("writable")) == 2


def test_recording_starting_during_a_refresh_reaches_settings_paused(qtbot, workers):
    """I6/R7-4: a TrendPlot that starts while the Refresh is reading the setup is refused by the meter
    layer's guard, and reaches `settings_paused` - never swallowed as a protocol error, never published
    after the fact, and the recording is not ended."""
    link = sim199c.fake_link(mode="scope")
    meter = FlukeScopeMeter(link)
    port = link._port
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    real_exchange = link.exchange

    def exchange(command, reply, **kw):
        out = real_exchange(command, reply, **kw)
        if command.split(" ", 1)[0] == "IS" and not port.recording:
            port.recording = True                   # a recording starts right after the first IS answer
        return out

    link.exchange = exchange
    mark = len(port.log)
    drv.refresh.emit()
    until(qtbot, lambda: rec.args("settings_paused") or rec.args("done") or rec.args("failed"), timeout=20000)
    assert rec.args("settings_paused"), rec.args("failed")
    assert rec.args("settings") == [] and rec.args("writable") == [] and rec.args("write_blocked") == []
    sent = [line.split(" ")[0] for line in port.log[mark:]]
    assert "QS" not in sent, sent
    assert port.recording and port.stopped_by is None


def test_set_settings_writes_back_up_and_read_back(qtbot, workers, tmp_path):
    """A write is validated, backed up under the desk config's captures folder, programmed and read back:
    `settings_written` carries the read-back settings, the backup's path and the write's id (R7-8), then
    `settings` the same read-back, and the backup file holds the setup as it was before."""
    meter = meter_199c(MANUAL_199C_RAW)
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec, drv = Recorder(worker), Driver(worker)
    drv.set_settings.emit({"A probe": "10:1"}, 7)
    until(qtbot, lambda: rec.args("settings_written") or rec.args("failed"), timeout=30000)
    assert rec.args("failed") == []
    # `settings_written` is not the last word: the read-back `settings` and `done` follow it
    until(qtbot, lambda: ("set_settings",) in rec.args("done") or rec.args("failed"), timeout=30000)
    assert rec.args("failed") == []
    (settings, backup, wid), = rec.args("settings_written")
    assert wid == 7                                     # R7-8: the outcome carries the write's id
    assert settings["A probe"] == "10:1"
    assert backup == str(tmp_path / "setup-backups" / "fluke199c" / Path(backup).name)
    path = Path(backup)
    assert path.exists()
    assert json.loads(path.read_text(encoding="utf-8"))["settings"]["A probe"] == "1:1"
    assert rec.args("settings")[-1][0]["A probe"] == "10:1"
    assert rec.args("done")[-1] == ("set_settings",)


def test_set_settings_refuses_an_unverified_value(qtbot, workers, tmp_path):
    """A value the meter was never verified with is refused before anything is sent: no backup is written,
    and the write's own failure says the choices the meter does take."""
    meter = meter_199c(MANUAL_199C_RAW)
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec, drv = Recorder(worker), Driver(worker)
    drv.set_settings.emit({"Timebase": "2 ns/div"}, 3)
    until(qtbot, lambda: rec.args("settings_write_failed") or rec.args("done"), timeout=20000)
    assert rec.args("settings_write_failed"), "the unverified value was accepted"
    assert "5 ns/div" in rec.args("settings_write_failed")[0][0]   # the message lists the choices
    assert rec.args("settings_write_failed")[0][1] == 3            # R7-8: the outcome carries the write's id
    assert rec.args("failed") == []                 # a write's failure is the write's own, never generic
    assert rec.args("settings_written") == []
    assert list((tmp_path / "setup-backups").rglob("*")) == [] if (tmp_path / "setup-backups").exists() else True


def test_set_settings_on_an_auto_meter_with_no_way_out_says_how_to_give_it_one(qtbot, workers, tmp_path):
    """AUTO on and register 15 empty. The register is not read first (a 199C's `QS 15` answers its live setup),
    so the backup is written and `RS 15` sent; the meter refuses it, which changes nothing, and the write's own
    outcome says so, how to store the setup MetriDeck recalls, and where the backup is."""
    meter = meter_199c()                     # the sim's default scope setup has AUTO on; no register is stored
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec, drv = Recorder(worker), Driver(worker)
    drv.set_settings.emit({"Timebase": "200us"}, 4)
    until(qtbot, lambda: rec.args("settings_write_failed") or rec.args("done"), timeout=20000)
    ((text, wid),) = rec.args("settings_write_failed")
    assert wid == 4
    assert "would not recall setup register 15 to leave AUTO, and was not changed" in text
    assert "store that setup in register 15" in text
    assert rec.args("failed") == []
    assert rec.args("settings_written") == [] and rec.args("auto_left") == []
    (backup,) = (tmp_path / "setup-backups" / "fluke199c").glob("*.fluke-setup.json")
    assert str(backup) in text


def test_set_settings_on_an_auto_meter_leaves_auto_by_the_manual_register(qtbot, workers, tmp_path):
    """AUTO on, register 15 holding a setup stored with AUTO off: the write recalls it, then writes the setup
    AUTO had with AUTO off and the change. The meter's AUTO rule is on in the sim, so a write that skipped the
    recall would be refused; `auto_left` says which register took the meter out of AUTO."""
    link = sim199c.fake_link(mode="scope", auto_refuses_writes=True, manual_register=15)
    meter = FlukeScopeMeter(link)
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec, drv = Recorder(worker), Driver(worker)
    mark = len(link._port.log)
    drv.set_settings.emit({"Timebase": "1 ms/div"}, 5)
    until(qtbot, lambda: ("set_settings",) in rec.args("done") or rec.args("settings_write_failed")
          or rec.args("failed"), timeout=30000)
    assert rec.args("settings_write_failed") == [] and rec.args("failed") == []
    (settings, backup, wid), = rec.args("settings_written")
    assert wid == 5 and settings["Timebase"] == "1 ms/div"
    assert rec.args("auto_left") == [(15,)]
    commands = [line.split(" ")[0] for line in link._port.log[mark:]]
    assert commands.index("RS") < commands.index("PS")
    assert {n.id: n.data for n in parse_setup(link._port.setup)}[115] == b"\x00"
    saved = json.loads(Path(backup).read_text(encoding="utf-8"))
    assert saved["settings"]["Timebase"] != "1 ms/div"      # the backup is the setup AUTO had


def test_a_failed_reading_configure_says_what_it_left_the_meter_with(qtbot, workers, tmp_path):
    """Review finding 5: a reading change is a setup write, and its failure is worded like one. Here the link
    dies after `RS 15` took the meter out of AUTO: the outcome is uncertain, says the meter may have register
    15's setup now, and names the backup of the setup it had. The job is busy, like the meter's other actions."""
    link = sim199c.fake_link(mode="scope", auto_refuses_writes=True, manual_register=15)
    meter = FlukeScopeMeter(link)

    def link_drops():
        raise OSError("the link dropped after the recall")

    meter.arm = link_drops
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec, drv = Recorder(worker), Driver(worker)
    drv.configure_reading.emit("R2", "Hz", "B")
    until(qtbot, lambda: rec.args("reading_config_failed"), timeout=20000)
    (slot, text), = rec.args("reading_config_failed")
    assert slot == "R2"
    assert text.startswith("the write outcome is uncertain: the link dropped after the recall")
    assert "may now have that register's setup" in text
    (backup,) = (tmp_path / "setup-backups" / "fluke199c").glob("*.fluke-setup.json")
    assert str(backup) in text
    assert (True,) in rec.args("busy")


def test_a_reading_configure_refused_before_the_backup_says_it_was_not_sent(qtbot, workers, tmp_path):
    meter = meter_199c(MANUAL_199C_RAW)
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec, drv = Recorder(worker), Driver(worker)
    drv.configure_reading.emit("R2", "Hz", "C")             # no input C: refused before the backup is written
    until(qtbot, lambda: rec.args("reading_config_failed"), timeout=20000)
    (_slot, text), = rec.args("reading_config_failed")
    assert text.startswith("the write was not sent: ")
    assert not (tmp_path / "setup-backups").exists() or not list((tmp_path / "setup-backups").rglob("*.json"))


def test_a_reading_configure_whose_recall_is_refused_says_the_meter_was_not_changed(qtbot, workers, tmp_path):
    link = sim199c.fake_link(mode="scope", auto_refuses_writes=True)      # AUTO on, register 15 empty
    meter = FlukeScopeMeter(link)
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec, drv = Recorder(worker), Driver(worker)
    drv.configure_reading.emit("R2", "Hz", "B")
    until(qtbot, lambda: rec.args("reading_config_failed"), timeout=20000)
    (_slot, text), = rec.args("reading_config_failed")
    assert "would not recall setup register 15 to leave AUTO, and was not changed" in text
    assert "PS" not in [line.split(" ")[0] for line in link._port.log]


class _RecallDriver(QObject):
    go = Signal(int, str, bool, object)


def test_a_recall_and_capture_that_fails_after_the_recall_says_so_where_the_person_reads_it(qtbot, workers,
                                                                                            tmp_path):
    """The bench, 2026-12-14: the capture after `RS 15` failed, and the status bar said only that the meter
    refused B's waveform - not that the meter now had register 15's setup, nor where the one it had was saved.
    The generic failure the panel shows carries both; the tagged `capture_failed` keeps them too."""
    link = sim199c.fake_link(mode="scope")
    link._port.stored[15] = link._port.setup
    meter = FlukeScopeMeter(link)
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec, drv = Recorder(worker), _RecallDriver()
    drv.go.connect(worker.recall_and_capture)

    def breaks(*_args, **_kwargs):
        raise FlukeRejected("QW 10", 2, 0, "execution error: the command is not valid in the meter's present state")

    meter.capture = breaks
    drv.go.emit(15, "A", False, 7)
    until(qtbot, lambda: rec.args("failed") and rec.args("capture_failed"), timeout=20000)
    (backup,) = (tmp_path / "setup-backups" / "fluke199c").glob("*.fluke-setup.json")
    ((text,),) = rec.args("failed")
    assert "the meter now has setup register 15, recalled before the capture failed" in text
    assert str(backup) in text and text.count(str(backup)) == 1
    ((tag, why),) = rec.args("capture_failed")
    assert tag == 7 and "the meter now has setup register 15" in why


def test_set_settings_failure_after_a_backup_names_it(qtbot, workers, tmp_path):
    """A write the link refuses after the backup was written says where the backup is, so the person can
    restore what the meter was set to: the driver attaches the path, and the write's outcome - uncertain,
    because the link died mid-write (R7-15) - names it."""
    meter = meter_199c(MANUAL_199C_RAW)
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec, drv = Recorder(worker), Driver(worker)

    def refuse(raw):
        raise OSError("the link dropped mid-write")

    meter._link.program_setup = refuse
    drv.set_settings.emit({"Timebase": "200us"}, 5)
    until(qtbot, lambda: rec.args("settings_write_failed") or rec.args("settings_written"), timeout=20000)
    assert rec.args("settings_written") == []
    (text, wid), = rec.args("settings_write_failed")
    assert wid == 5                                     # R7-8: the outcome carries the write's id
    assert rec.args("failed") == []
    backups = list((tmp_path / "setup-backups" / "fluke199c").glob("*.fluke-setup.json"))
    assert len(backups) == 1
    assert text == f"the write outcome is uncertain: the link dropped mid-write; backup: {backups[0]}"


def test_a_readback_mismatch_is_said_with_both_values(qtbot, workers, tmp_path):
    """Final review finding 6: a meter that accepts the PS but keeps its own value fails the read-back,
    and the write's own outcome names the setting, the value asked for and the value the meter has -
    decoded from the post-write setup - so the GUI can flash the affected field without reading the
    meter again. The outcome keeps its (str, int) shape: text, then the write's id."""
    meter = meter_199c(MANUAL_199C_RAW)
    port = meter._link._port
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec, drv = Recorder(worker), Driver(worker)

    orig_receive = port._receive_block

    def accept_but_keep(data):
        orig_receive(data)
        if port._block is None:
            port.setup = MANUAL_199C_RAW      # the PS is acknowledged; the meter keeps its own Timebase

    port._receive_block = accept_but_keep
    drv.set_settings.emit({"Timebase": "200us"}, 11)
    until(qtbot, lambda: rec.args("settings_write_failed") or rec.args("settings_written"), timeout=20000)
    assert rec.args("settings_written") == []
    (text, wid), = rec.args("settings_write_failed")
    assert wid == 11                                    # R7-8: the outcome carries the write's id
    assert "Timebase" in text and "node 111" in text
    assert "asked for 200 µs/div" in text
    assert "the meter has 50 µs/div" in text            # the manual setup's own timebase, decoded
    assert rec.args("failed") == []                     # a write's failure is the write's own, never generic
    # F6: the failed write's own signal carries the meter's value and the mismatched setting, same id
    (mismatch, rid), = rec.args("write_mismatch")
    assert rid == 11
    assert mismatch == {"settings": ["Timebase"], "readback": {"Timebase": "50 µs/div"}}


def test_set_settings_needs_a_captures_folder(qtbot, workers):
    """A worker built without a captures folder cannot back a write up, and says so instead of writing
    settings with no way back."""
    meter = meter_199c(MANUAL_199C_RAW)
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    drv.set_settings.emit({"Timebase": "200us"}, 6)
    until(qtbot, lambda: rec.args("settings_write_failed") or rec.args("done"), timeout=20000)
    assert rec.args("settings_write_failed"), "the write went ahead with no backup folder"
    assert "backup" in rec.args("settings_write_failed")[0][0].lower()
    assert rec.args("settings_write_failed")[0][1] == 6            # R7-8: the outcome carries the write's id
    assert rec.args("failed") == []
    assert rec.args("settings_written") == []


def test_set_settings_propagates_a_takeover(qtbot, workers, tmp_path):
    """A `Preempted` from a write drops the connection and is said as the write's own outcome: with no
    backup attached the write never started (R7-15), and the takeover handling is the worker's usual one.
    The bare `failed` is not also said."""
    meter = StubMeter()
    worker = workers(connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec = Recorder(worker)
    worker._meter = meter

    def takeover(changes, backup_dir):
        raise Preempted("lost hold", by={"name": "other"})

    meter.set_settings = takeover
    worker.set_settings({"A probe": "10:1"}, 8)
    until(qtbot, lambda: rec.args("settings_write_failed"), timeout=10000)
    assert rec.args("settings_write_failed") == [("the write was not sent: lost hold", 8)]
    assert rec.args("failed") == []
    assert worker._meter is None


def test_a_settings_write_says_writing_not_busy(qtbot, workers, tmp_path):
    """I2/R7-5 on the worker's side: a `set_settings` job is marked as a write - `writing` True while it
    runs and False when it ends - and never sends the generic `busy`, so the panel can keep the form
    enabled through a write (picks go to `_pending`) while every other meter action stays gated."""
    meter = meter_199c(MANUAL_199C_RAW)
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec, drv = Recorder(worker), Driver(worker)
    entered, release = threading.Event(), threading.Event()
    real_program = meter._link.program_setup

    def held(raw):
        entered.set()
        assert release.wait(20), "the test never released the held write"
        return real_program(raw)

    meter._link.program_setup = held
    try:
        drv.set_settings.emit({"A probe": "10:1"}, 9)
        assert entered.wait(20), "the write never reached the meter"
        # the signal crosses from the worker thread, so the event loop must run to see it
        until(qtbot, lambda: rec.args("writing"), timeout=5000)
        assert rec.args("writing") == [(True,)]
        assert rec.args("busy") == []           # not the generic busy: the form stays enabled
        release.set()
        until(qtbot, lambda: rec.args("settings_written") or rec.args("settings_write_failed"), timeout=30000)
        assert rec.args("settings_written"), rec.args("settings_write_failed")
        assert rec.args("settings_written")[0][2] == 9            # R7-8: the outcome carries the write's id
        until(qtbot, lambda: len(rec.args("writing")) > 1)        # (the job ends after it has told the outcome)
        assert rec.args("writing") == [(True,), (False,)]
        assert rec.args("busy") == []
        assert rec.args("done")[-1] == ("set_settings",)
    finally:
        release.set()


def _raise_from_program_setup(meter, exc):
    """Make the meter's `PS` raise `exc` the way a link or the meter itself would."""
    def refuse(raw):
        raise exc
    meter._link.program_setup = refuse


def _drop_edit_after_program(meter, raw_setup):
    """Let the `PS` through, then put the pre-write setup back, so the read-back will not match."""
    port = meter._link._port
    real_program = meter._link.program_setup

    def program_then_drop(raw):
        real_program(raw)
        port.setup = raw_setup

    meter._link.program_setup = program_then_drop


@pytest.mark.parametrize("branch", ["preempted", "outage", "refused", "readback"],
                         ids=["Preempted with .backup", "outage with .backup",
                              "meter refusal FlukeRejected", "SetReadbackError"])
def test_a_post_backup_write_failure_is_said_once_with_the_backup(qtbot, workers, tmp_path, branch):
    """I4/R7-7/R7-15: a write that fails after its backup was written answers once, tied to the write, on
    `settings_write_failed`. The meter's definite answers keep their own words; every other outcome -
    a takeover, an outage - is said as uncertain - and all of them name the backup path whatever
    classification branch runs, with the bare `failed` not also said. The recovery that applies still
    runs on the exception."""
    meter = meter_199c(MANUAL_199C_RAW)
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec, drv = Recorder(worker), Driver(worker)

    if branch == "preempted":
        _raise_from_program_setup(meter, Preempted("lost hold", by={"name": "other"}))
    elif branch == "outage":
        _raise_from_program_setup(meter, DsoError("lost connection to the scope service: connection closed"))
    elif branch == "refused":
        _raise_from_program_setup(meter, FlukeRejected("PS", 2, 0, "AUTO is on"))
    else:
        _drop_edit_after_program(meter, MANUAL_199C_RAW)

    drv.set_settings.emit({"A probe": "10:1"}, 11)
    until(qtbot, lambda: rec.args("settings_write_failed") or rec.args("settings_written"), timeout=30000)
    assert rec.args("settings_written") == []
    (text, wid), = rec.args("settings_write_failed")
    assert wid == 11                                    # R7-8: the outcome carries the write's id
    assert rec.args("failed") == [], "a write's failure is the write's own, never also generic"
    backups = list((tmp_path / "setup-backups" / "fluke199c").glob("*.fluke-setup.json"))
    assert len(backups) == 1, "the backup was not written before the PS"
    assert text.count(str(backups[0])) == 1, text
    assert str(backups[0]) in text

    if branch == "preempted":
        assert text == f"the write outcome is uncertain: lost hold; backup: {backups[0]}"
        assert worker._meter is None            # takeover recovery ran: the meter was dropped
    elif branch == "outage":
        assert text == ("the write outcome is uncertain: lost connection to the scope service: "
                        f"connection closed; backup: {backups[0]}")
        assert worker._meter is None            # outage recovery ran: the next call reconnects
    else:
        assert worker._meter is not None        # no recovery needed: the meter is still there
        if branch == "refused":
            assert text.startswith("Fluke PS rejected (acknowledge 2)")   # the meter's own refusal


def test_a_second_write_failure_is_not_swallowed_by_the_outage_dedupe(qtbot, workers, tmp_path):
    """I4: the outage is reported once on `failed`, but every write's own failure is still said: a
    second write that dies in the same outage answers on `settings_write_failed` again."""
    meter = meter_199c(MANUAL_199C_RAW)
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec, drv = Recorder(worker), Driver(worker)
    outage = DsoError("lost connection to the scope service: connection closed")
    _raise_from_program_setup(meter, outage)

    for i in range(2):
        worker._meter = meter
        drv.set_settings.emit({"A probe": "10:1"}, i + 1)
        until(qtbot, lambda: len(rec.args("settings_write_failed")) >= i + 1, timeout=20000)
    assert len(rec.args("settings_write_failed")) == 2
    assert [wid for _text, wid in rec.args("settings_write_failed")] == [1, 2]   # R7-8: each its own id
    assert rec.args("failed") == [], "the write's failure is not the generic outage message"


def test_an_override_aborted_write_wait_answers_with_its_id(qtbot, workers, tmp_path):
    """R7-8/N3: an override that cuts a write's wait for the meter lock ends the write with its own
    terminal outcome - `settings_write_failed` carrying the write's id - never silently, so the panel can
    reset from it instead of draining the abandoned edits on a later, unrelated write. The aborted wait's
    connection is still dropped and closed, as the quiet drop did."""
    meter = StubMeter()
    worker = workers(connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec = Recorder(worker)
    worker._meter = meter
    with worker._state_lock:
        worker._overridden_wait = True          # what `_do_override` sets when it cuts a blocked wait
    worker._write_failure(DsoError("lost connection to the scope service: connection closed"), 9)
    (text, wid), = rec.args("settings_write_failed")
    assert wid == 9                             # R7-8: the outcome carries the write's id
    assert text.startswith("the write was not sent:")
    assert rec.args("failed") == []             # still never the bare `failed`
    assert rec.args("settings_written") == []
    assert worker._meter is None                # the aborted wait's connection was dropped ...
    assert "close" in meter.calls               # ... and closed, as the quiet drop did


def test_a_backup_word_without_the_path_still_gets_the_path_appended(qtbot, workers, tmp_path):
    """I4/R7-15: the path decides, never the word. A failure whose text happens to contain "backup" but not
    the path still gets `; backup: <path>` appended whenever the exception carries one - worded by the one
    rule, uncertain because a backup exists - and a text that already names the path does not get it twice."""
    meter = StubMeter()
    worker = workers(connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec = Recorder(worker)
    worker._meter = meter
    backup = tmp_path / "setup-backups" / "fluke123" / "20261210-010203.fluke-setup.json"

    exc = DsoError("the backup the meter kept could not be verified")   # the word, no path
    exc.backup = backup
    worker._write_failure(exc, 4)
    (text, wid), = rec.args("settings_write_failed")
    assert wid == 4
    assert text == f"the write outcome is uncertain: the backup the meter kept could not be verified; backup: {backup}"

    named = DsoError(f"the write failed; backup: {backup}")             # the path already named
    named.backup = backup
    worker._write_failure(named, 5)
    text2, wid2 = rec.args("settings_write_failed")[-1]
    assert wid2 == 5
    assert text2 == f"the write outcome is uncertain: the write failed; backup: {backup}"
    assert text2.count(str(backup)) == 1


def test_write_interrupted_by_shutdown_emits_one_outcome(qtbot, workers, tmp_path):
    """R7-11 / N8: a write interrupted after backup / during program_setup emits its single terminal
    outcome (`settings_write_failed`) saying the outcome is uncertain and naming the backup path."""
    entered = threading.Event()
    release = threading.Event()
    meter = meter_199c(MANUAL_199C_RAW)
    real_program = meter._link.program_setup

    def blocked_program(raw):
        entered.set()
        if not release.wait(10):
            raise RuntimeError("timed out")
        raise Cancelled("aborted by shutdown")

    meter._link.program_setup = blocked_program
    real_abort = meter.abort

    def abort_and_release():
        release.set()
        real_abort()

    meter.abort = abort_and_release
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec, drv = Recorder(worker), Driver(worker)
    drv.set_settings.emit({"A probe": "10:1"}, 7)
    assert entered.wait(10), "write never reached program_setup"
    assert worker.shutdown(10.0) is True
    until(qtbot, lambda: rec.args("settings_write_failed"))
    assert rec.args("settings_written") == []
    (text, wid), = rec.args("settings_write_failed")
    backups = list(tmp_path.rglob("*.fluke-setup.json"))
    assert len(backups) == 1
    assert wid == 7
    assert "uncertain" in text
    assert "not sent" not in text
    assert f"backup: {backups[0]}" in text


def test_write_interrupted_before_backup_says_not_sent(qtbot, workers, tmp_path):
    """N8 / R7-11 / R7-15: a write interrupted before any backup or PS is sent has no backup to classify
    by, so its one terminal outcome says the write was not sent, with the interruption as the reason, and
    no path."""
    entered = threading.Event()
    release = threading.Event()
    meter = meter_199c(MANUAL_199C_RAW)
    real_setup = meter.setup

    def blocked_pre_setup():
        entered.set()
        if not release.wait(10):
            raise RuntimeError("timed out")
        raise Cancelled("aborted by shutdown")

    meter.setup = blocked_pre_setup
    real_abort = meter.abort

    def abort_and_release():
        release.set()
        real_abort()

    meter.abort = abort_and_release
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec, drv = Recorder(worker), Driver(worker)
    drv.set_settings.emit({"A probe": "10:1"}, 8)
    assert entered.wait(10), "write never reached pre-write setup"
    assert worker.shutdown(10.0) is True
    until(qtbot, lambda: rec.args("settings_write_failed"))
    assert rec.args("settings_written") == []
    (text, wid), = rec.args("settings_write_failed")
    assert wid == 8
    assert text == "the write was not sent: aborted by shutdown"
    assert "backup" not in text
    assert list(tmp_path.rglob("*.fluke-setup.json")) == []


def test_service_gone_during_programming_is_uncertain_and_still_recovers(qtbot, workers, tmp_path):
    """R7-15 / N8: a service disconnect during `program_setup` with the worker still running carries the
    backup the driver attached, so its outcome says the write outcome is uncertain and names the backup -
    and the outage recovery still runs on the original exception: the meter is dropped."""
    meter = meter_199c(MANUAL_199C_RAW)
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec, drv = Recorder(worker), Driver(worker)

    def gone(raw):
        raise ServiceGone("lost connection to the scope service: connection closed")

    meter._link.program_setup = gone
    drv.set_settings.emit({"A probe": "10:1"}, 12)
    until(qtbot, lambda: rec.args("settings_write_failed") or rec.args("settings_written"), timeout=20000)
    assert rec.args("settings_written") == []
    (text, wid), = rec.args("settings_write_failed")
    backups = list((tmp_path / "setup-backups" / "fluke199c").glob("*.fluke-setup.json"))
    assert len(backups) == 1
    assert wid == 12
    assert text == ("the write outcome is uncertain: lost connection to the scope service: "
                    f"connection closed; backup: {backups[0]}")
    assert rec.args("failed") == []             # the write's outcome is its own, never the generic failed
    assert worker._meter is None                # outage recovery ran: the next call reconnects


def test_readback_decode_failure_during_shutdown_is_uncertain(qtbot, workers, tmp_path):
    """R7-15 / N8: shutdown begins after the `PS` went through and the read-back decode then raises. The
    driver's wrapper carries the backup, so the write's one terminal outcome - said even while stopping
    (R7-11) - says the outcome is uncertain and names the backup, never "not sent"."""
    entered = threading.Event()
    release = threading.Event()
    meter = meter_199c(MANUAL_199C_RAW)
    real_program = meter._link.program_setup
    port = meter._link._port

    def program_then_corrupt(raw):
        entered.set()
        if not release.wait(10):
            raise RuntimeError("timed out")
        real_program(raw)
        port.setup = edit_setup(port.setup, {113: bytes.fromhex("000000017f")})   # decode will raise

    meter._link.program_setup = program_then_corrupt
    real_abort = meter.abort

    def abort_and_release():
        release.set()
        real_abort()

    meter.abort = abort_and_release
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec, drv = Recorder(worker), Driver(worker)
    drv.set_settings.emit({"Trigger slope": "falling"}, 13)
    assert entered.wait(10), "write never reached program_setup"
    assert worker.shutdown(10.0) is True
    until(qtbot, lambda: rec.args("settings_write_failed"))
    assert rec.args("settings_written") == []
    (text, wid), = rec.args("settings_write_failed")
    backups = list((tmp_path / "setup-backups" / "fluke199c").glob("*.fluke-setup.json"))
    assert len(backups) == 1
    assert wid == 13
    assert "uncertain" in text
    assert "not sent" not in text
    assert f"backup: {backups[0]}" in text
    assert text.count(str(backups[0])) == 1


def test_ps_refusal_during_shutdown_keeps_the_refusal_and_the_backup(qtbot, workers, tmp_path):
    """R7-15 / N8: a `PS` refusal (the meter's definite answer, `FlukeRejected` with the backup attached)
    arriving during shutdown keeps the meter's own refusal words and the backup path - it is not worded
    "not sent" nor "uncertain", because the meter answered."""
    entered = threading.Event()
    release = threading.Event()
    meter = meter_199c(MANUAL_199C_RAW)

    def refuse(raw):
        entered.set()
        if not release.wait(10):
            raise RuntimeError("timed out")
        raise FlukeRejected("PS", 1, 0, "AUTO is on")

    meter._link.program_setup = refuse
    real_abort = meter.abort

    def abort_and_release():
        release.set()
        real_abort()

    meter.abort = abort_and_release
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec, drv = Recorder(worker), Driver(worker)
    drv.set_settings.emit({"A probe": "10:1"}, 14)
    assert entered.wait(10), "write never reached program_setup"
    assert worker.shutdown(10.0) is True
    until(qtbot, lambda: rec.args("settings_write_failed"))
    assert rec.args("settings_written") == []
    (text, wid), = rec.args("settings_write_failed")
    backups = list((tmp_path / "setup-backups" / "fluke199c").glob("*.fluke-setup.json"))
    assert len(backups) == 1
    assert wid == 14
    assert text.startswith("Fluke PS rejected (acknowledge 1)")   # the meter's own refusal
    assert "the meter refused the edited setup (AUTO is on)" in text
    assert "not sent" not in text
    assert "uncertain" not in text
    assert f"backup: {backups[0]}" in text
    assert text.count(str(backups[0])) == 1


def test_set_settings_after_shutdown_emits_one_outcome(qtbot, workers, tmp_path):
    """R7-11 (N4): a `set_settings` call made after shutdown has begun emits `settings_write_failed`
    straight away with its write_id."""
    meter = meter_199c(MANUAL_199C_RAW)
    worker = workers(FLUKE199C_CONFIG, connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec = Recorder(worker)
    assert worker.shutdown(10.0) is True
    worker.set_settings({"A probe": "10:1"}, 42)
    assert rec.args("settings_written") == []
    (text, wid), = rec.args("settings_write_failed")
    assert wid == 42
    assert text == "the write was not sent: the worker is closing"


# ---- closing it --------------------------------------------------------------------------------

def test_shutdown_aborts_blocked_call(qtbot, rig, workers, tmp_path):
    """Closing the window must not wait for a 20 s screen transfer: the call is cut short from the GUI
    thread, and the service finishes the transaction by itself."""
    worker = workers()
    rec, drv = Recorder(worker), Driver(worker)
    rig.port.arm("QP 0,0")
    drv.save_screenshot.emit(str(tmp_path / "screen"))
    assert rig.port.entered.wait(10), "the transfer never reached the meter"
    assert test_slots.holder_name(rig.meter_status()) == "MetriDeck"
    started = time.monotonic()
    assert worker.shutdown() is True
    assert time.monotonic() - started < 5.0
    assert worker.qthread.isFinished()
    assert rec.args("failed") == []                    # a worker being closed says nothing
    rig.port.gate.set()                                # the service finishes the transfer it was in
    wait_until(lambda: rig.meter_status()["holder"] is None, timeout=10)
    wait_until(lambda: rig.status()["clients"] == [], timeout=10)


@pytest.mark.parametrize("stalled_connection", [1, 2, 3], ids=["discovery", "probe", "hello"])
def test_shutdown_during_connect(qtbot, workers, tmp_path, stalled_connection):
    """A connect that has not finished is cancellable too, at each of its three stages, and is not retried."""
    service = StubService(tmp_path, protocol2=True, stall_at=stalled_connection)
    try:
        worker = workers()
        drv = Driver(worker)
        drv.refresh.emit()
        assert service.stalled.wait(5), "the service never stalled that connection"
        started = time.monotonic()
        assert worker.shutdown() is True
        assert time.monotonic() - started < 5.0
        assert worker.qthread.isFinished()
        time.sleep(0.3)
        assert len(service.requests) == stalled_connection      # nothing re-connected after the shutdown
    finally:
        service.close()


def test_shutdown_is_repeatable_and_needs_no_connection(qtbot, workers):
    """An idle worker stops at once; a second call says so again (the window retries until True)."""
    worker = workers(connect=lambda *a, **kw: StubMeter())
    assert worker.shutdown(2.0) is True
    assert worker.shutdown(2.0) is True


def test_shutdown_drops_results_after_it_began(qtbot, workers):
    """Results emitted after `shutdown()` began are dropped deliberately. The meter answers a call that was
    already running - nothing here cuts a stub - but the panel is closing and must hear nothing of it."""
    meter = GatedCaptureMeter()
    worker = workers(connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    drv.capture.emit("A", False, object(), None)
    until(qtbot, lambda: meter.in_capture.is_set(), timeout=10000)
    threading.Timer(0.3, meter.gate.set).start()        # the meter answers while the window is closing
    assert worker.shutdown(5.0) is True
    assert worker.qthread.isFinished()
    qtbot.wait(400)                                    # a late result would have reached the panel by now
    assert rec.args("captured") == [] and rec.args("done") == []
    assert rec.args("settings") == [] and rec.args("failed") == []


def test_shutdown_cuts_a_release_that_is_not_a_job(qtbot, workers, monkeypatch):
    """`_release_override()` runs off the override timer, not from `_run`: `shutdown()` has to cut the
    connection it is waiting for whatever it finds, or the GUI thread waits out its whole timeout."""
    monkeypatch.setattr(ScopeWorker, "OVERRIDE_KEEP_S", 0.3)
    meter = CutReleaseMeter()
    worker = workers(connect=lambda *a, **kw: meter)
    drv = Driver(worker)
    drv.override.emit()
    assert meter.releasing.wait(10), "the override timer never released the meter"
    started = time.monotonic()
    assert worker.shutdown(5.0) is True
    assert time.monotonic() - started < 4.0
    assert "abort" in meter.calls and "release" in meter.calls


# ---- ask and override ----------------------------------------------------------------------------

def test_cold_worker_override_and_release(qtbot, rig, workers, monkeypatch):
    """Override works on a worker that has never connected, without waiting for the holder, and lets go of
    its own accord once `OVERRIDE_KEEP_S` has passed."""
    monkeypatch.setattr(ScopeWorker, "OVERRIDE_KEEP_S", 0.4)
    rig.fluke("A", share=False)                           # another program holds the meter (`rig` lets go)
    worker = workers()                                # cold: nothing has been asked of it yet
    rec, drv = Recorder(worker), Driver(worker)
    started = time.monotonic()
    drv.override.emit()
    until(qtbot, lambda: test_slots.holder_name(rig.meter_status()) == "MetriDeck", timeout=5000)
    assert time.monotonic() - started < 2.0            # it never queued behind A
    assert rig.port.opens == 0                         # and it asked the meter nothing
    until(qtbot, lambda: rec.args("released"), timeout=5000)
    wait_until(lambda: rig.meter_status()["holder"] is None, timeout=5)
    assert rec.args("failed") == []


def test_override_released_after_the_next_action(qtbot, rig, workers, monkeypatch):
    """A granted override is held until the next action is over, then released."""
    monkeypatch.setattr(ScopeWorker, "OVERRIDE_KEEP_S", 30.0)
    rig.fluke("A", share=False)                           # another program holds the meter (`rig` lets go)
    worker = workers()
    rec, drv = Recorder(worker), Driver(worker)
    drv.override.emit()
    until(qtbot, lambda: test_slots.holder_name(rig.meter_status()) == "MetriDeck", timeout=5000)
    qtbot.wait(300)
    assert rec.args("released") == []                  # still held: its keep time has not passed
    drv.refresh.emit()
    until(qtbot, lambda: rec.args("released"), timeout=10000)
    assert len(rec.args("identity")) == 1              # the action itself ran while we held the meter
    wait_until(lambda: rig.meter_status()["holder"] is None, timeout=5)


def test_ask_release_reaches_the_holder(qtbot, rig, workers, monkeypatch):
    """Ask works on a cold worker too: it needs no meter access, and the panel is told about it."""
    holder = remote(rig, monkeypatch, instrument="fluke123", name="A", share=True)
    asked: list[str] = []
    holder.on_release_request(lambda who: asked.append(who["name"]))
    worker = workers()
    rec, drv = Recorder(worker), Driver(worker)
    try:
        with holder.hold():
            drv.ask_release.emit()
            wait_until(lambda: bool(asked), timeout=5)
            until(qtbot, lambda: rec.args("done"), timeout=5000)
        assert asked == ["MetriDeck"]
        assert rec.args("failed") == []
        assert rec.args("done")[0][0]
    finally:
        holder.close()


def test_no_meter_io_while_the_gui_waits(qtbot, rig, workers):
    """The slots only queue: the calling (GUI) thread is back before the meter has answered anything."""
    worker = workers()
    rec, drv = Recorder(worker), Driver(worker)
    rig.port.arm("ID")                                 # the first command of the first op stops at the meter
    started = time.monotonic()
    drv.refresh.emit()
    assert time.monotonic() - started < 3                      # the GUI thread never entered the meter
    assert rig.port.entered.wait(10), "the meter was not reached off the GUI thread"
    rig.port.gate.set()
    until(qtbot, lambda: rec.args("done") or rec.args("failed"), timeout=10000)


# ---- what the panel asks for besides the readings ----------------------------------------------------

def test_worker_locks_and_unlocks_the_keypad(qtbot, workers):
    meter = StubMeter()
    worker = workers(connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    drv.set_keypad.emit(True)
    until(qtbot, lambda: rec.args("done"), timeout=5000)
    assert meter.calls[-1] == "keypad True"
    drv.set_keypad.emit(False)
    until(qtbot, lambda: len(rec.args("done")) == 2, timeout=5000)
    assert meter.calls[-1] == "keypad False"
    assert rec.args("failed") == []


def test_worker_switches_the_meter_off(qtbot, workers):
    """`power_off` is an action the panel offers; Power on is not (a meter that is off cannot be reached)."""
    assert "power_off" in FlukeWorker.ACTIONS
    meter = StubMeter()
    worker = workers(connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    drv.run_action.emit("power_off")
    until(qtbot, lambda: rec.args("done"), timeout=5000)
    assert rec.args("done") == [("power_off",)]
    assert meter.calls == ["power_off"]
    assert rec.args("failed") == []


def test_worker_explains_a_waveform_the_meter_refuses(qtbot, workers):
    """What the old Fluke tab told the user, told now through the worker: the meter's own words plus what
    to change on it, never just an acknowledge number."""
    meter = StubMeter()
    meter.refuse_once = [FlukeRejected("QW 11", 2, 8, "not valid in the meter's present state")]
    worker = workers(connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    drv.capture.emit("A", False, object(), None)
    until(qtbot, lambda: rec.args("failed"), timeout=5000)
    (why,), = rec.args("failed")
    assert "not valid in the meter's present state" in why
    assert "Roll mode" in why


def test_worker_capture_emits_decoded_settings_not_record_keys(qtbot, workers):
    meter = Fluke123.open(None, fake=True)
    worker = workers(connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    drv.capture.emit("AB", False, object(), None)
    until(qtbot, lambda: rec.args("settings"), timeout=10000)
    (panel_settings,), = rec.args("settings")
    assert panel_settings["A range"] == "500 mV/div"
    assert panel_settings["Timebase"] == "500 µs/div"
    for forbidden in (":CHANnel1:COUPling", ":CHANnel1:SCALe", "Channel 1 label",
                      "Fluke identity", "Fluke first sample (s from trigger)",
                      "Fluke waveform clock", "Instrument"):
        assert forbidden not in panel_settings


@pytest.mark.parametrize("command, letter", [
    ("QW 10", "A"), ("QW 11", "A"), ("QW 20", "B"), ("QW 21", "B"),
])
def test_worker_explains_refused_waveform_naming_the_asked_input(qtbot, workers, command, letter):
    meter = StubMeter()
    meter.refuse_once = [FlukeRejected(command, 2, 0, "execution error")]
    worker = workers(connect=lambda *a, **kw: meter)
    rec, drv = Recorder(worker), Driver(worker)
    drv.capture.emit("B" if letter == "B" else "A", False, object(), None)
    until(qtbot, lambda: rec.args("failed"), timeout=5000)
    (why,), = rec.args("failed")
    assert why.startswith(f"The meter refused to send input {letter}'s waveform.")
    assert "Roll mode" in why
    assert "execution error" in why and command in why


# ---- F1: immutable config/port binding across cold connect and reconnect ----------------------------

def _write_registry(entries: list[tuple[str, str]]) -> None:
    instruments_path().write_text(json.dumps(
        {"format": 1, "instruments": [{"id": ident, "model": "fluke123", "port": port}
                                      for ident, port in entries]}), encoding="utf-8")


def test_worker_cold_refuses_external_same_id_port_replacement(qtbot, make_service, workers):
    """External COM6->COM8 replacement before a cold worker connects: Clear memories and Power off must be
    refused and never reach COM8."""
    from metrideck.instruments.registry import InstrumentConfig

    com8 = InstrumentConfig("fluke123", "fluke123", "COM8")
    ports = {("fluke123", "COM6"): test_slots.MeterPort(), ("fluke123", "COM8"): test_slots.MeterPort()}

    def open_link(cfg):
        port = ports[(cfg.id, cfg.port)]
        def open_port(*a, **kw):
            port.is_open = True
            port.opens += 1
            port.baudrate = 1200
            return port
        link = test_slots.SerialLink(cfg.port, open_port=open_port)
        link.open()
        return link

    _write_registry([("fluke123", "COM6")])
    worker = workers(InstrumentConfig("fluke123", "fluke123", "COM6"))
    rec, drv = Recorder(worker), Driver(worker)

    _write_registry([("fluke123", "COM8")])
    make_service(lambda resource, ms: FakeTransport(), instruments=[HANTEK, com8],
                 open_fluke_link=open_link)
    drv.run_action.emit("clear_memory")
    until(qtbot, lambda: len(rec.args("failed")) >= 1, timeout=5000)
    drv.run_action.emit("power_off")
    until(qtbot, lambda: len(rec.args("failed")) >= 2, timeout=5000)

    assert "COM8" in rec.args("failed")[0][0] and "COM6" in rec.args("failed")[0][0]
    assert ports[("fluke123", "COM8")].opens == 0
    assert ports[("fluke123", "COM8")].log == []
    assert rec.args("done") == []


def test_worker_reconnect_refuses_external_same_id_port_replacement(qtbot, make_service, workers):
    """External COM6->COM8 replacement after a worker connected and lost its service: reconnect must still
    require COM6 and never reach COM8."""
    from metrideck.instruments.registry import InstrumentConfig

    com6 = InstrumentConfig("fluke123", "fluke123", "COM6")
    com8 = InstrumentConfig("fluke123", "fluke123", "COM8")
    ports = {("fluke123", "COM6"): test_slots.MeterPort(), ("fluke123", "COM8"): test_slots.MeterPort()}

    def open_link(cfg):
        port = ports[(cfg.id, cfg.port)]
        def open_port(*a, **kw):
            port.is_open = True
            port.opens += 1
            port.baudrate = 1200
            return port
        link = test_slots.SerialLink(cfg.port, open_port=open_port)
        link.open()
        return link

    _write_registry([("fluke123", "COM6")])
    svc1, _ = make_service(lambda resource, ms: FakeTransport(), instruments=[HANTEK, com6],
                           open_fluke_link=open_link)
    worker = workers("fluke123")
    rec, drv = Recorder(worker), Driver(worker)
    drv.refresh.emit()
    until(qtbot, lambda: len(rec.args("done")) == 1, timeout=10000)
    assert ports[("fluke123", "COM6")].opens == 1

    svc1.stop()
    wait_until(lambda: read_endpoint(service_dir()) is None, timeout=10)
    drv.refresh.emit()
    until(qtbot, lambda: len(rec.args("failed")) == 1, timeout=5000)

    _write_registry([("fluke123", "COM8")])
    make_service(lambda resource, ms: FakeTransport(), instruments=[HANTEK, com8],
                 open_fluke_link=open_link)

    drv.run_action.emit("clear_memory")
    until(qtbot, lambda: len(rec.args("failed")) >= 2, timeout=5000)
    drv.run_action.emit("power_off")
    until(qtbot, lambda: len(rec.args("failed")) >= 3, timeout=5000)

    assert "COM8" in rec.args("failed")[1][0] and "COM6" in rec.args("failed")[1][0]
    assert "COM8" in rec.args("failed")[2][0] and "COM6" in rec.args("failed")[2][0]
    assert ports[("fluke123", "COM8")].opens == 0
    assert ports[("fluke123", "COM8")].log == []


# ---- F2: bounded acquisition wait and independent holder-management requests ----------------------

def test_ordinary_io_acquisition_is_bounded_when_held(qtbot, rig, workers, monkeypatch):
    """Refresh while another client holds the meter fails after the acquisition bound with a clear message."""
    monkeypatch.setattr(FlukeWorker, "ACQUIRE_WAIT_S", 0.3, raising=False)
    holder = rig.fluke("A", share=False)
    try:
        worker = workers()
        rec, drv = Recorder(worker), Driver(worker)
        started = time.monotonic()
        drv.refresh.emit()
        until(qtbot, lambda: rec.args("failed"), timeout=2500)
        assert time.monotonic() - started < 2.0
        (why,), = rec.args("failed")
        assert "A" in why and "still has the meter" in why
        assert rig.port.opens == 0
    finally:
        holder.close()


def test_ask_and_override_complete_promptly_right_after_refresh_while_held(qtbot, rig, workers, monkeypatch):
    """While another client holds the meter and Refresh is already queued waiting, Ask to release and
    Override still complete promptly without waiting behind Refresh."""
    monkeypatch.setattr(FlukeWorker, "ACQUIRE_WAIT_S", 10.0, raising=False)
    monkeypatch.setattr(ScopeWorker, "OVERRIDE_KEEP_S", 30.0)
    holder = remote(rig, monkeypatch, instrument="fluke123", name="A", share=True)
    asked: list[str] = []
    holder.on_release_request(lambda who: asked.append(who["name"]))
    try:
        with holder.hold():
            worker = workers()
            rec, drv = Recorder(worker), Driver(worker)
            drv.refresh.emit()
            wait_until(lambda: any(w["name"] == "MetriDeck" for w in rig.meter_status()["waiting"]), timeout=5)

            t0 = time.monotonic()
            drv.ask_release.emit()
            wait_until(lambda: asked == ["MetriDeck"], timeout=2.0)
            assert time.monotonic() - t0 < 1.5

            t1 = time.monotonic()
            drv.override.emit()
            until(qtbot, lambda: test_slots.holder_name(rig.meter_status()) == "MetriDeck", timeout=2000)
            assert time.monotonic() - t1 < 1.5
    finally:
        holder.close()


# ---- N1: the override releases the connection the service actually granted -------------------------

def test_override_releases_the_granted_connection_after_ask_during_an_action(qtbot, rig, workers, monkeypatch):
    """N1: Override grants the hold to the control connection; the action adopts it. An Ask during that
    action makes a fresh control connection, and the release at the action's end must still land on the
    connection that was granted - not the new one. Afterwards the slot is free and the idle close brings
    the simulated meter back to 1200 baud."""
    from metrideck.service import slots

    monkeypatch.setattr(ScopeWorker, "OVERRIDE_KEEP_S", 30.0)   # only the finished action can release
    monkeypatch.setattr(slots, "FLUKE_IDLE_CLOSE_S", 0.2)
    rig.fluke("A", share=False)                                 # another program holds the meter
    worker = workers()
    rec, drv = Recorder(worker), Driver(worker)

    drv.override.emit()                                         # the hold is granted to the ctrl connection
    until(qtbot, lambda: test_slots.holder_name(rig.meter_status()) == "MetriDeck", timeout=5000)
    until(qtbot, lambda: ("override",) in rec.args("done"), timeout=5000)

    rig.port.arm("ID")                                          # the action adopts that connection...
    drv.refresh.emit()
    assert rig.port.entered.wait(10), "refresh never reached the simulated meter"

    drv.ask_release.emit()                                      # ...and Ask replaces the ctrl connection
    until(qtbot, lambda: worker._ctrl_meter is not None, timeout=5000)

    rig.port.gate.set()                                         # the action ends: its release must land
    until(qtbot, lambda: rec.args("released"), timeout=10000)
    wait_until(lambda: rig.meter_status()["holder"] is None, timeout=5)
    wait_until(lambda: rig.port.meter_baud == 1200 and not rig.port.is_open, timeout=5)
    assert rec.args("failed") == []


def test_ask_and_second_override_during_an_action_do_not_lose_the_release(qtbot, rig, workers, monkeypatch):
    """N1: Ask and a second Override arrive while an action runs on the adopted (granted) connection.
    The granted release must not be redirected or lost; afterwards the slot is free and the fake meter's
    idle close runs, restoring 1200 baud."""
    from metrideck.service import slots

    monkeypatch.setattr(ScopeWorker, "OVERRIDE_KEEP_S", 30.0)   # only the finished action can release
    monkeypatch.setattr(slots, "FLUKE_IDLE_CLOSE_S", 0.2)
    rig.fluke("A", share=False)
    worker = workers()
    rec, drv = Recorder(worker), Driver(worker)

    drv.override.emit()
    until(qtbot, lambda: test_slots.holder_name(rig.meter_status()) == "MetriDeck", timeout=5000)
    until(qtbot, lambda: ("override",) in rec.args("done"), timeout=5000)

    rig.port.arm("ID")                                          # the action adopts the granted link...
    drv.refresh.emit()
    assert rig.port.entered.wait(10), "refresh never reached the simulated meter"

    drv.ask_release.emit()                                      # a fresh control connection appears
    until(qtbot, lambda: worker._ctrl_meter is not None, timeout=5000)
    drv.override.emit()                                         # and the second Override arrives mid-action

    rig.port.gate.set()
    until(qtbot, lambda: rec.args("released"), timeout=10000)
    wait_until(lambda: rig.meter_status()["holder"] is None, timeout=5)
    wait_until(lambda: rig.port.meter_baud == 1200 and not rig.port.is_open, timeout=5)


def test_second_override_after_action_with_prior_ask_releases_and_restores_1200(qtbot, rig, workers, monkeypatch):
    """N1: Ask during an action on the adopted connection, then after the action frees the slot, another
    holder takes it and a second Override runs on the Ask-created control socket. Both holds are released
    and idle close restores 1200 baud."""
    from metrideck.service import slots

    monkeypatch.setattr(ScopeWorker, "OVERRIDE_KEEP_S", 0.5)
    monkeypatch.setattr(slots, "FLUKE_IDLE_CLOSE_S", 0.2)
    rig.fluke("A", share=False)
    worker = workers()
    rec, drv = Recorder(worker), Driver(worker)

    drv.override.emit()
    until(qtbot, lambda: test_slots.holder_name(rig.meter_status()) == "MetriDeck", timeout=5000)
    until(qtbot, lambda: ("override",) in rec.args("done"), timeout=5000)

    rig.port.arm("ID")
    drv.refresh.emit()
    assert rig.port.entered.wait(10), "refresh never reached the simulated meter"

    drv.ask_release.emit()
    until(qtbot, lambda: worker._ctrl_meter is not None, timeout=5000)
    rig.port.gate.set()
    until(qtbot, lambda: rec.args("released"), timeout=5000)
    wait_until(lambda: rig.meter_status()["holder"] is None, timeout=5)

    rig.fluke("B", share=False)
    wait_until(lambda: test_slots.holder_name(rig.meter_status()) == "B", timeout=5)
    drv.override.emit()
    until(qtbot, lambda: test_slots.holder_name(rig.meter_status()) == "MetriDeck", timeout=5000)
    until(qtbot, lambda: len(rec.args("released")) >= 2, timeout=5000)
    wait_until(lambda: rig.meter_status()["holder"] is None, timeout=5)
    wait_until(lambda: rig.port.meter_baud == 1200 and not rig.port.is_open, timeout=5)
    assert rec.args("failed") == []


def test_second_override_timer_not_stopped_by_stale_release_stop(qtbot, rig, workers, monkeypatch):
    """P1: Ask creates a second control connection, a second Override is queued while control's event
    queue is gated, and the I/O action releases the first grant (queuing its timer stop after the second
    Override). When control unblocks, it grants the second Override and starts its timer, then delivers the
    first grant's stale stop. With no following action, the second grant must still time out and release,
    freeing the slot and letting idle close return the simulated meter to 1200 baud."""
    from metrideck.service import slots

    class CtrlGate(QObject):
        trigger = Signal()

        def __init__(self) -> None:
            super().__init__()
            self.entered = threading.Event()
            self.gate = threading.Event()

        @Slot()
        def block(self) -> None:
            self.entered.set()
            self.gate.wait(10)

    monkeypatch.setattr(ScopeWorker, "OVERRIDE_KEEP_S", 0.4)
    monkeypatch.setattr(slots, "FLUKE_IDLE_CLOSE_S", 0.2)
    rig.fluke("A", share=False)
    worker = workers()
    rec, drv = Recorder(worker), Driver(worker)

    # 1. First Override granted on initial control connection; action adopts it and blocks on meter.
    drv.override.emit()
    until(qtbot, lambda: test_slots.holder_name(rig.meter_status()) == "MetriDeck", timeout=5000)
    until(qtbot, lambda: ("override",) in rec.args("done"), timeout=5000)

    rig.port.arm("ID")
    drv.refresh.emit()
    assert rig.port.entered.wait(10), "refresh never reached the simulated meter"

    # 2. Ask creates a second control connection; wait until Ask finishes on control.
    drv.ask_release.emit()
    until(qtbot, lambda: worker._ctrl_meter is not None and len(rec.args("done")) >= 2, timeout=5000)

    # 3. Gate control's event queue so Override 2 queues ahead of grant 1's stale timer stop.
    ctrl_gate = CtrlGate()
    ctrl_gate.moveToThread(worker._ctrl_thread)
    ctrl_gate.trigger.connect(ctrl_gate.block)
    try:
        ctrl_gate.trigger.emit()
        assert ctrl_gate.entered.wait(5), "control thread did not enter the gate"

        drv.override.emit()                                     # queued ahead of stale stop
        rig.port.gate.set()                                     # I/O action releases grant 1
        until(qtbot, lambda: len(rec.args("released")) == 1, timeout=5000)
        wait_until(lambda: rig.meter_status()["holder"] is None, timeout=5)

        rig.fluke("B", share=False)                             # another client takes the freed slot
        wait_until(lambda: test_slots.holder_name(rig.meter_status()) == "B", timeout=5)

        ctrl_gate.gate.set()                                    # control runs Override 2, then stale stop 1
        until(qtbot, lambda: test_slots.holder_name(rig.meter_status()) == "MetriDeck", timeout=5000)

        # No following action: Override 2's timer must still fire after OVERRIDE_KEEP_S.
        until(qtbot, lambda: len(rec.args("released")) >= 2, timeout=5000)
        wait_until(lambda: rig.meter_status()["holder"] is None, timeout=5)
        wait_until(lambda: rig.port.meter_baud == 1200 and not rig.port.is_open, timeout=5)
        assert rec.args("failed") == []
    finally:
        ctrl_gate.gate.set()
        rig.port.gate.set()


@pytest.mark.parametrize("factory", [
    lambda: Preempted("lost hold", by={"name": "other"}),
    lambda: ServiceGone("lost connection to the scope service: connection closed"),
    lambda: DsoError("the MetriDeck service is stopping"),
], ids=["Preempted", "ServiceGone", "SlotStopping"])
def test_worker_classifies_propagated_set_settings_service_errors_as_takeover_or_outage(qtbot, workers, tmp_path, factory):
    """Service/connection errors propagated unchanged from `set_settings` (with `.backup` attached) still
    trigger the worker's drop/outage handling."""
    meter = StubMeter()
    worker = workers(connect=lambda *a, **kw: meter)
    rec = Recorder(worker)
    worker._meter = meter

    exc = factory()
    exc.backup = tmp_path / "backup.fluke-setup.json"
    worker._failure(exc)

    assert worker._meter is None
    assert rec.args("failed") == [(str(exc),)]


def test_a_readback_mismatch_without_a_decoded_value_still_names_its_setting(qtbot, workers, tmp_path):
    """Review I2: when the post-write setup carries no value for the edited node, the failure still names the
    setting, with an empty read-back, so the panel can settle that field; other failures carry None."""
    from metrideck.errors import DsoError
    from metrideck.instruments.fluke.writable import SetReadbackError
    meter = StubMeter()
    worker = workers(connect=lambda *a, **kw: meter, captures_dir=tmp_path)
    rec = Recorder(worker)
    worker._meter = meter

    def absent(changes, backup_dir):
        raise SetReadbackError("A coupling", 10, tmp_path / "bk.json", wanted="AC", readback=None)

    meter.set_settings = absent
    worker.set_settings({"A coupling": "AC"}, 21)
    until(qtbot, lambda: rec.args("settings_write_failed"), timeout=10000)
    assert rec.args("write_mismatch") == [({"settings": ["A coupling"], "readback": {}}, 21)]

    def other(changes, backup_dir):
        raise DsoError("nope")

    meter.set_settings = other
    worker.set_settings({"A coupling": "AC"}, 22)
    until(qtbot, lambda: len(rec.args("settings_write_failed")) == 2, timeout=10000)
    assert len(rec.args("write_mismatch")) == 1               # only a read-back mismatch carries one
