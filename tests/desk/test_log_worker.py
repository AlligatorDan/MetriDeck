"""The Log worker's own connections: what a Stop may close, which instruments it may open, and the one
completion it owes the view.

No test here touches the bench. The worker's real connectors are used only against an in-process fake
service or a socket of the test's own, and the two low-level openers (`pyvisa`, `serial.Serial`) are
refused for this whole module, as they are in `tests/datalog`: a red test once went looking for real USB
and a real COM port.
"""
from __future__ import annotations

import contextlib
import importlib
import json
import logging
import os
import socket
import threading
import time
from collections import deque
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import Qt  # noqa: E402
from metrideck.datalog.definition import LogDefinition, ReadingRef  # noqa: E402
from metrideck.desk.log_worker import LogWorker  # noqa: E402
from metrideck.errors import DsoError  # noqa: E402
from metrideck.fake import FakeTransport  # noqa: E402

from .conftest import make_capture  # noqa: E402


@pytest.mark.parametrize("model", ["owon-xdm1041", "rigol-dho800", "siglent-spd3303x"])
def test_log_connections_use_the_service_and_can_be_cancelled(model, monkeypatch):
    from metrideck.service import launch
    from metrideck.service.client import RemoteTransport

    event, calls = threading.Event(), []
    tracking = {"cancel": event, "on_socket": calls.append}
    monkeypatch.setattr(launch, "ensure_service", lambda **kw: calls.append(kw))
    monkeypatch.setattr(launch, "service_entry", lambda *args, **kw: (object(), {}))

    def connect(*args, **kw):
        calls.append(kw)
        raise DsoError("stop here")
    monkeypatch.setattr(RemoteTransport, "connect", connect)
    connector = LogWorker()._connector(model)
    with pytest.raises(DsoError, match="stop here"), connector(
            ident="meter", port="COM9" if model == "owon-xdm1041" else "127.0.0.1:5025",
            kind="gui", share=True, name="test log", **tracking):
        pytest.fail("should not have connected")
    assert calls[0] == tracking
    assert calls[-1].items() >= {**tracking, "name": "test log", "kind": "gui", "share": True}.items()


@pytest.mark.parametrize("model", ["owon-xdm1041", "rigol-dho800", "siglent-spd3303x"])
def test_the_log_does_not_go_past_a_service_missing_the_instrument(model, monkeypatch):
    from metrideck.service import launch

    monkeypatch.setattr(launch, "ensure_service", lambda **kw: None)
    monkeypatch.setattr(launch, "service_entry", lambda *args, **kw: None)
    connector = LogWorker()._connector(model)
    with pytest.raises(DsoError, match="does not have 'meter'"), connector(
            ident="meter", port="COM9" if model == "owon-xdm1041" else "127.0.0.1:5025",
            kind="gui", share=True, name="test log", cancel=None, on_socket=None):
        pytest.fail("should not have connected")


@pytest.fixture(autouse=True)
def no_real_instruments(monkeypatch):
    """USB and the serial ports are refused, exactly as in `tests/datalog`: a log test that reaches them
    is a bug, and it says so here rather than going to the bench."""

    def refuse(what: str):
        def opener(*args, **kwargs):
            raise AssertionError(f"a desk log test tried to reach real hardware: {what}")
        return opener

    for module_name, attribute, what in (
            ("pyvisa", "ResourceManager", "pyvisa: a USB/VISA scan or open"),
            ("serial", "Serial", "pyserial: a COM port")):
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        monkeypatch.setattr(module, attribute, refuse(what))


# ---- the bench these tests log from ------------------------------------------------------------------


class FakeSource:
    """One instrument of a log, answering without hardware: what the worker's runner reads.

    `failing` makes every read raise, so each row publishes its warnings. `gated` stands in for an
    instrument in the middle of a `measure`: the read waits on `release` until the test lets it go, which
    is how a test catches a Stop arriving while a row is in flight. A read that has to wait says so in
    `parks`, which it counts itself: a test that closes the gate and then waits for that count to move
    knows which read is standing there, without any timing assumption. `answered` counts the reads that
    got through, which is how a test knows how many rows the log has published without asking the worker.
    """

    def __init__(self, ident: str, model: str, *, failing: str | None = None,
                 gated: bool = False) -> None:
        self.id = ident                                    # noqa: A003 - the Source protocol's name
        self.model = model
        self.failing = failing
        self.entered = threading.Event()                   # a read has started
        self.release = threading.Event()                   # ... and may finish
        if not gated:
            self.release.set()                             # by default a read answers straight away
        self.reads = 0
        self.parks = 0                                     # reads standing at a closed gate
        self.answered = 0                                  # reads that got through, and published
        self.captures = 0

    def identity(self) -> str:
        return f"Fake {self.model} serial 1"

    def units(self, readings):
        return {name: "V" for name in readings}

    def hold(self, wait_s):
        return contextlib.nullcontext()

    def read(self, readings):
        self.reads += 1
        self.entered.set()
        if not self.release.is_set():
            self.parks += 1                                # this read is the one the gate is holding
            if not self.release.wait(10.0):
                raise AssertionError("the test never let this read finish")
        self.answered += 1
        if self.failing is not None:
            raise DsoError(self.failing)
        return {name: (1.5, None) for name in readings}

    def snapshot(self) -> dict[str, str]:
        return {"input on": "on"}

    def capture(self):
        self.captures += 1
        return make_capture(), {"timebase scale": "0.001"}


@pytest.fixture
def bench():
    """Fake connectors for a `LogWorker`, and the sources they handed out.
    Each is a context manager, as the real ones are: it is called with the worker's `cancel` event and
    `on_socket` tracker, it yields its source, and it is closed when the log ends - which is how a
    meter's session is made to end at 1200 baud. Set `bench.gated = True` before starting the log to have
    every read wait on its source's `release` until the test lets it go."""
    made: dict[str, FakeSource] = {}
    calls: dict[str, dict] = {}
    bench = type("Bench", (), {"sources": made, "calls": calls, "gated": False})()

    def connect(ident: str, model: str):
        @contextlib.contextmanager
        def connector(**kw):
            calls[ident] = kw
            source = FakeSource(ident, model, gated=bench.gated)
            made[ident] = source
            try:
                yield source
            finally:
                source.closed = True
        return connector

    bench.connect_hantek = connect("hantek", "dso2d15")
    bench.connect_fluke = connect("fluke123", "fluke123")
    return bench


def connector(source: FakeSource):
    """A fake connector that hands out `source` and closes it when the log ends."""
    @contextlib.contextmanager
    def connect(**kw):
        try:
            yield source
        finally:
            source.closed = True
    return connect


def definition(**kw) -> LogDefinition:
    kw.setdefault("name", "Bench log")
    kw.setdefault("readings", (ReadingRef("hantek", "ch1.freq"),))
    kw.setdefault("interval_s", 0.2)
    return LogDefinition(**kw)


def many_readings(count: int = 20) -> tuple[ReadingRef, ...]:
    """Both channels, several items each: one failed row publishes one warning per reading, which is how
    these tests fill a queue faster than a GUI can empty it."""
    from metrideck.instruments.models import MODELS

    return tuple(ReadingRef("hantek", name) for name in MODELS["dso2d15"].readings[:count])


class Recorder:
    """What a worker said, and when."""

    def __init__(self, worker: LogWorker) -> None:
        self.finished: list[str] = []
        self.finished_at: float | None = None
        self.wakeups: list[float] = []
        worker.finished.connect(self._finished)
        worker.pending.connect(self._wakeup)

    def _finished(self, reason: str) -> None:
        self.finished_at = time.monotonic()
        self.finished.append(reason)

    def _wakeup(self) -> None:
        self.wakeups.append(time.monotonic())


@pytest.fixture
def worker(qtbot, bench):
    """Real `LogWorker`s on their own threads, logging from `bench`; every one stopped at teardown."""
    started: list[LogWorker] = []

    def make(**kw) -> LogWorker:
        kw.setdefault("connect_hantek", bench.connect_hantek)
        kw.setdefault("connect_fluke", bench.connect_fluke)
        w = LogWorker(**kw)
        started.append(w)
        return w.start()

    yield make
    for w in started:
        w.stop_log()
        assert w.shutdown(5.0), f"{w} would not stop"


def log_files(folder: Path) -> list[Path]:
    return sorted(folder.glob("*.csv"))


# ---- starting, running and stopping a log --------------------------------------------------------------


def test_start_stop_writes_csv(qtbot, worker, bench, tmp_path):
    w = worker()
    rec = Recorder(w)
    out = tmp_path / "logs"
    w.start_log(definition(), out)

    def rows() -> int:
        snap = w.snapshot()
        return 0 if snap is None else snap.rows

    qtbot.waitUntil(lambda: rows() >= 3, timeout=10_000)
    w.stop_log()
    qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)

    assert rec.finished == ["stopped"]                      # exactly one, whatever the way out
    csv = log_files(out)
    assert len(csv) == 1
    lines = csv[0].read_text(encoding="utf-8").splitlines()
    assert lines[0] == "time,elapsed_s,hantek.ch1.freq [V]"
    assert len(lines) == 1 + rows()
    assert all(line.split(",")[2] == "1.5" for line in lines[1:])

    sidecar = json.loads(csv[0].with_suffix(".json").read_text(encoding="utf-8"))
    assert sidecar["stop_reason"] == "stopped"
    assert sidecar["rows"] == rows()
    assert "kind" not in sidecar                            # a runner log is not a TrendPlot download
    assert sidecar["instruments"]["hantek"]["identity"] == "Fake dso2d15 serial 1"

    # the connect was a shared GUI client, cancellable, on the same event the runner stops on
    kw = bench.calls["hantek"]
    assert kw["kind"] == "gui" and kw["share"] is True and kw["name"] == "MetriDeck log"
    assert kw["cancel"] is w.stop_event
    tracker = bench.calls["hantek"]["on_socket"]
    assert tracker.window is not None                    # its sockets are the worker's to close while that
    assert tracker.window is not w._window               # connect opens - and that window is shut now
    assert bench.sources["hantek"].closed is True           # the log ended, and its instrument with it


def test_waveforms_land_in_the_log_group(qtbot, worker, tmp_path):
    """`waveform_every` rows: each capture is saved through the window's Library as part of the log's own
    group, which is how the Library can say which waveform came from which log."""
    from metrideck.records.library import Library

    library = Library(tmp_path / "captures")
    w = worker(library=library)
    rec = Recorder(w)
    w.start_log(definition(waveform_every=2, max_rows=4), tmp_path / "logs")
    qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)
    assert rec.finished == ["rows"]

    records = library.list_captures()
    assert records, "no waveform was saved"
    stem = log_files(tmp_path / "logs")[0].stem
    assert all(rec.group is not None and rec.group["id"] == stem for rec in records)


def test_stop_during_long_interval(qtbot, worker, bench, tmp_path):
    """A row in flight when Stop comes: the log ends as soon as that read lets go, not when the next
    interval is due - which here would be a minute away."""
    bench.gated = True                                       # the read waits until the test lets it go
    w = worker()
    rec = Recorder(w)
    w.start_log(definition(interval_s=60.0), tmp_path / "logs")

    qtbot.waitUntil(lambda: "hantek" in bench.sources, timeout=10_000)   # the connect made its source
    source = bench.sources["hantek"]
    assert source.entered.wait(10.0), "no row ever started"

    w.stop_log()
    stopped_at = time.monotonic()
    qtbot.wait(300)                                        # the read is still in flight
    assert rec.finished == []
    source.release.set()

    qtbot.waitUntil(lambda: bool(rec.finished), timeout=5_000)
    took = rec.finished_at - stopped_at
    assert took < 4, f"Stop answered {took:.2f} s after it was asked for"      # (the next interval: 60 s)
    assert rec.finished == ["stopped"]
    assert w.snapshot().rows <= 1                          # the in-flight row, and nothing after it


def test_startup_failure_emits_finished(qtbot, worker, meter_registry, tmp_path):
    """An instrument that refuses to connect is the log's ending, in words, and exactly one `finished`."""

    def refuse(**kw):
        raise DsoError("could not open COM6: no meter there")

    w = worker(connect_fluke=refuse)
    rec = Recorder(w)
    w.start_log(definition(readings=(ReadingRef("fluke123", "A.main"),)), tmp_path / "logs")

    qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)
    assert len(rec.finished) == 1
    assert rec.finished[0].startswith("failed")
    assert "could not open COM6: no meter there" in rec.finished[0]
    assert log_files(tmp_path / "logs") == []               # nothing started, so nothing is left behind
    snap = w.snapshot()
    assert snap.finished == rec.finished[0]
    assert any("no meter there" in notice for notice in snap.notices)


# ---- Stop while the instruments are still being connected ----------------------------------------------


class StalledConnect:
    """A connect that blocks the way a real one does, and unwinds when its owner cancels it.

    It hands a socket to `on_socket` (as the discovery status read and the `hello` do) and then waits to
    be cancelled: the worker sets `cancel` and closes the socket it was given, and the connect raises
    `DsoError("cancelled")` the way `check_cancel` does. Each `peer` is the other end of one of those
    sockets: it sees the close."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.cancelled = threading.Event()
        self.sockets: list[socket.socket] = []
        self.peers: list[socket.socket] = []

    def __call__(self, *args, **kwargs):
        cancel, on_socket = kwargs["cancel"], kwargs["on_socket"]
        assert cancel is not None and on_socket is not None, "this connect is not cancellable"
        sock, peer = socket.socketpair()
        peer.settimeout(5.0)
        self.sockets.append(sock)
        self.peers.append(peer)
        on_socket(sock)
        self.entered.set()
        deadline = time.monotonic() + 10.0
        while not cancel.is_set():
            if time.monotonic() > deadline:
                raise AssertionError("the log never cancelled this connect")
            time.sleep(0.005)
        self.cancelled.set()
        raise DsoError("cancelled")

    def peers_closed(self) -> bool:
        """Every socket this connect handed over is shut down: its other end reads nothing."""
        for peer in self.peers:
            try:
                if peer.recv(1) != b"":
                    return False
            except OSError:
                return False
        return True


def stalled(monkeypatch, where: str) -> StalledConnect:
    """Block a real connect at `where`, with the socket it opened there tracked by its owner.

    "discovery" is the status read that looks for a service; "hello" is the connect that queues for the
    instrument, which needs a service to have been found - so that one is answered with an endpoint of
    this test's, never by starting a service process."""
    stall = StalledConnect()
    from metrideck.service import launch

    if where == "discovery":
        monkeypatch.setattr(launch, "ensure_service", stall)
    elif where == "hello":
        from metrideck.instruments.fluke import remote
        from metrideck.service.client import RemoteTransport
        from metrideck.service.endpoint import Endpoint

        monkeypatch.setattr(launch, "ensure_service",
                            lambda *a, **k: Endpoint(port=1, token="x", pid=os.getpid()))
        monkeypatch.setattr(RemoteTransport, "connect", stall)
        monkeypatch.setattr(remote.ServiceFlukeLink, "connect", stall)
    else:
        raise ValueError(where)
    return stall


@pytest.fixture
def meter_registry(tmp_path, monkeypatch):
    """An instrument list with the bench's meter in it: a real Fluke connect needs its port."""
    from metrideck.instruments.registry import instruments_path

    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    instruments_path().write_text(json.dumps({"format": 1, "instruments": [
        {"id": "fluke123", "model": "fluke123", "port": "COM6"}]}), encoding="utf-8")


@pytest.mark.parametrize("instrument", ["hantek", "fluke123"])
@pytest.mark.parametrize("where", ["discovery", "hello"])
def test_stop_during_startup(qtbot, monkeypatch, tmp_path, meter_registry, instrument, where):
    """Stop arrives while the instruments are still being connected: the log ends within a second, with
    nothing written and every socket of that connect closed, no service started and no port opened."""
    stall = stalled(monkeypatch, where)
    opened = []
    from metrideck.transport import VisaTransport

    monkeypatch.setattr(VisaTransport, "open", classmethod(lambda cls, *a, **k: opened.append(a)))

    w = LogWorker()                                        # the real connectors: this test is about them
    w.start()
    try:
        rec = Recorder(w)
        readings = (ReadingRef("hantek", "ch1.freq"),) if instrument == "hantek" \
            else (ReadingRef("fluke123", "A.main"),)
        w.start_log(definition(readings=readings), tmp_path / "logs")
        assert stall.entered.wait(10.0), f"the {instrument} connect never reached {where}"

        started_at = time.monotonic()
        w.stop_log()
        qtbot.waitUntil(lambda: bool(rec.finished), timeout=1_000)
        assert rec.finished_at - started_at < 1.0
        assert rec.finished == ["stopped"]
        assert stall.cancelled.is_set()
        assert stall.peers_closed(), "a socket of the cancelled connect was left open"
        assert log_files(tmp_path / "logs") == []
        assert not opened, "a cancelled connect fell through to opening USB directly"
    finally:
        assert w.shutdown(5.0)


def test_stop_during_startup_never_opens_a_port(qtbot, monkeypatch, tmp_path, meter_registry):
    """A cancelled meter connect never reaches a serial port: a meter's session always ends through its
    client, so nothing here may have opened COM6 at 1200 baud."""
    stall = stalled(monkeypatch, "discovery")
    ports = []
    import serial

    monkeypatch.setattr(serial, "Serial", lambda *a, **k: ports.append(a))

    w = LogWorker()
    w.start()
    try:
        rec = Recorder(w)
        w.start_log(definition(readings=(ReadingRef("fluke123", "A.main"),)), tmp_path / "logs")
        assert stall.entered.wait(10.0)
        w.stop_log()
        qtbot.waitUntil(lambda: bool(rec.finished), timeout=1_000)
        assert rec.finished == ["stopped"]
        assert ports == []
    finally:
        assert w.shutdown(5.0)


# ---- what a Stop may close, and when ---------------------------------------------------------------------


class WatchedSocket:
    """A socket that says whether anyone shut it down (what `stop_log()` does to a connect in progress) or
    only closed it (what the instrument's own client does at the end of a log). Every thing done to it is
    appended to `events` as it happens, so a test can ask what order they happened in."""

    def __init__(self, events: list[str] | None = None) -> None:
        self.sock, self.peer = socket.socketpair()
        self.events: list[str] = events if events is not None else []
        self.shutdowns = 0
        self.closed = False

    def shutdown(self, how: int) -> None:
        self.shutdowns += 1
        self.events.append("shutdown")
        self.sock.shutdown(how)

    def close(self) -> None:
        self.closed = True
        self.events.append("close")
        self.sock.close()

    def __getattr__(self, name):
        return getattr(self.sock, name)


@pytest.fixture
def gated_close(monkeypatch):
    """`stop_log()` at the moment it is about to shut a socket down, held there by the test. That is where
    the connector's handover is placed: whether giving up a socket and shutting it down are one operation
    or two is exactly what can be told apart from there."""
    real = LogWorker._close
    gate = type("Gate", (), {"inside": threading.Event(), "go": threading.Event(), "sockets": [],
                             "done": []})()

    def close(sock):
        gate.sockets.append(sock)
        gate.inside.set()
        if not gate.go.wait(10.0):
            raise AssertionError("the test never let the socket go")
        gate.done.append(sock)
        real(sock)

    monkeypatch.setattr(LogWorker, "_close", staticmethod(close))
    return gate


@pytest.fixture
def handing_socket():
    """A connector that hands its socket to the worker's tracker and then waits to be allowed to finish -
    so a test can have the handover land at a chosen moment. `events` records what happened, in order:
    `registered`, `handed over` (the source is the log's to use), and the client's own `goodbye` when the
    log lets the connection go. `made["source"]` is the instrument that handover opened up, and
    `made["thread"]` the thread all of it runs on - which is what lets a test recognise that thread's own
    way back into the socket lock: the handover."""
    def make(events: list[str]):
        made: dict[str, object] = {"handover": threading.Event()}

        @contextlib.contextmanager
        def connect(**kw):
            made["thread"] = threading.current_thread().name
            watched = WatchedSocket(events)
            kw["on_socket"](watched)
            events.append("registered")
            made["socket"] = watched
            if not made["handover"].wait(10.0):            # type: ignore[union-attr]
                raise AssertionError("the test never let the connect finish")
            events.append("handed over")
            source = FakeSource("hantek", "dso2d15")
            made["source"] = source
            try:
                yield source
            finally:
                events.append("goodbye")
                watched.close()                            # the client's own goodbye, never a shutdown

        return connect, made

    return make


@pytest.fixture
def handed_socket():
    """A connector that hands a socket to the worker's tracker (as a real `hello` does) and then stays
    connected: the source is handed over, and the socket is only closed when the log ends."""
    made: dict[str, object] = {}

    @contextlib.contextmanager
    def connect(**kw):
        watched = WatchedSocket()
        kw["on_socket"](watched)
        source = FakeSource("hantek", "dso2d15")
        made["socket"], made["source"] = watched, source
        try:
            yield source
        finally:
            watched.close()                                # the client's own goodbye, never a shutdown

    return connect, made


def test_stop_does_not_cut_a_socket_handed_over_after_startup(qtbot, tmp_path, handed_socket):
    """Once the connect has returned its source, the socket it opened belongs to that instrument's client:
    Stop ends the log and the client says its own goodbye - the worker must not shut the connection down
    under a read that is still in flight."""
    connect, made = handed_socket
    w = LogWorker(connect_hantek=connect).start()
    try:
        rec = Recorder(w)
        w.start_log(definition(interval_s=60.0), tmp_path / "logs")
        qtbot.waitUntil(lambda: "source" in made, timeout=10_000)
        watched: WatchedSocket = made["socket"]            # type: ignore[assignment]

        w.stop_log()
        qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)
        assert rec.finished == ["stopped"]
        assert watched.shutdowns == 0, "Stop shut down a live instrument connection"
        assert w._sockets == [], "the finished run left a socket behind for the next Stop to close"
    finally:
        assert w.shutdown(5.0)


def test_stop_during_hello_still_closes_the_socket_of_that_connect(qtbot, monkeypatch, tmp_path):
    """The other half of the same rule: while a connect has not returned, its sockets are the worker's to
    close, and a Stop that arrives first closes them as soon as they are handed over."""
    stall = stalled(monkeypatch, "hello")
    w = LogWorker()
    w.start()
    try:
        rec = Recorder(w)
        w.start_log(definition(), tmp_path / "logs")
        assert stall.entered.wait(10.0)
        w.stop_log()
        qtbot.waitUntil(lambda: bool(rec.finished), timeout=1_000)
        assert rec.finished == ["stopped"]
        assert stall.peers_closed(), "a socket of the cancelled connect was left open"
    finally:
        assert w.shutdown(5.0)


class OwnershipLock:
    """The worker's socket lock, watching one thing: what the connect's own thread does at the boundary
    where it hands its connection over. `arrived` says that thread got as far as the boundary - let in, or
    parked behind whoever holds the lock; `handed_over` says it was let in, so the transfer completed.

    A Stop that is between taking a socket and ending it is exactly who should be holding the lock there.
    So "arrived, not let in" is the good answer and "let in" is the defect: a connect let in there has
    taken delivery of a connection a Stop already had in hand."""

    def __init__(self, connect_thread: str) -> None:
        self._real = threading.Lock()
        self._connect_thread = connect_thread
        self.arrived = threading.Event()
        self.handed_over = threading.Event()
        self.trace: list[str] = []

    def __enter__(self) -> None:
        mine = threading.current_thread().name == self._connect_thread
        if mine and self._real.locked():
            self.trace.append("handoff waits behind the lock")
            self.arrived.set()
        if not self._real.acquire(True, 10.0):
            raise AssertionError("the socket lock never came free")
        if mine:
            self.trace.append("handoff acquired the lock")
            self.arrived.set()
            self.handed_over.set()
        else:
            self.trace.append("stop holds the lock")

    def __exit__(self, *exc: object) -> bool:
        self._real.release()
        return False


def test_a_stop_paused_over_a_socket_never_cuts_one_its_client_took_back(qtbot, tmp_path, handing_socket,
                                                                        gated_close):
    """Giving up a startup socket and shutting it down are one operation.

    The connect is let go while Stop is parked between taking its socket and ending it, and the socket lock
    is watched from that moment: what must happen is that the connect gets as far as its handover and is
    held there - arrived, not let in - so no instrument client ever takes delivery of a connection Stop is
    on its way to ending. Nothing here waits on a timer: the gate, the arrival and the completion are all
    witnessed, and every gate is opened and the Stop thread joined before the worker is shut down."""
    events: list[str] = []
    connect, made = handing_socket(events)
    w = LogWorker(connect_hantek=connect).start()
    stop_thread: threading.Thread | None = None
    try:
        rec = Recorder(w)
        w.start_log(definition(interval_s=60.0), tmp_path / "logs")
        qtbot.waitUntil(lambda: "registered" in events, timeout=10_000)

        lock = OwnershipLock(str(made["thread"]))          # the connect's thread, as the connector named it
        w._socket_lock = lock                              # nobody holds the old one: the connect is gated

        stop_thread = threading.Thread(target=w.stop_log, name="stop-log", daemon=True)
        stop_thread.start()                                # Stop, from another thread, mid-connect
        assert gated_close.inside.wait(10.0), "Stop never reached the socket it detached"

        made["handover"].set()                             # the connect may go on to its handover from here
        assert lock.arrived.wait(10.0), "the connect never reached the handover it takes ownership at"
        assert not lock.handed_over.is_set(), \
            f"the connect took ownership while Stop held its socket: {lock.trace}"
        assert "handoff waits behind the lock" in lock.trace, lock.trace

        gated_close.go.set()                               # Stop goes on with what it detached
        qtbot.waitUntil(lambda: len(gated_close.done) == len(gated_close.sockets), timeout=10_000)
        assert lock.handed_over.wait(10.0), "the handover never went through once Stop was done with it"
        qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)
        assert rec.finished == ["stopped"]
        assert events.index("shutdown") < events.index("goodbye"), \
            f"Stop shut down a connection its client already owned: {events}"
    finally:
        made["handover"].set()                             # every gate open, then join, then shut down
        gated_close.go.set()
        if stop_thread is not None:
            stop_thread.join(10.0)
            assert not stop_thread.is_alive(), "the Stop thread never came back"
        assert w.shutdown(5.0)


def test_a_socket_handed_over_after_the_connect_and_a_stop_is_left_alone(qtbot, tmp_path):
    """Registration says no before it asks about Stop. A callback from a connector whose connect long
    since returned names a socket that belongs to that instrument's client: whatever the person has asked
    for in the meantime, closing it here would cut a session the log has already let go of."""
    late: dict[str, object] = {}

    @contextlib.contextmanager
    def connect(**kw):
        watched = WatchedSocket()
        kw["on_socket"](watched)
        late["on_socket"] = kw["on_socket"]
        try:
            yield FakeSource("hantek", "dso2d15")
        finally:
            watched.close()

    w = LogWorker(connect_hantek=connect).start()
    try:
        rec = Recorder(w)
        w.start_log(definition(interval_s=60.0), tmp_path / "logs")
        qtbot.waitUntil(lambda: "on_socket" in late, timeout=10_000)
        w.stop_log()
        qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)   # the log is over: no connect running
        assert rec.finished == ["stopped"]

        straggler = WatchedSocket()
        late["on_socket"](straggler)                        # a callback outside any connect's window
        assert straggler.shutdowns == 0, "a callback outside the connect's window shut a socket down"
        assert w._sockets == [], "a socket was left behind for a later Stop to close"
    finally:
        assert w.shutdown(5.0)


def test_a_finished_connects_callback_owns_nothing_while_another_opens(qtbot, tmp_path, meter_registry):
    """A callback belongs to its own connect, not to whichever connect happens to be opening.

    The scope's connect has returned - its connection belongs to its client now - and the meter's connect
    is inside its own window, held at a gate the test set. A callback that arrives from the scope's connect
    there names a socket its client owns: it must be neither added to what a later Stop would close nor
    ended on the spot. Two connects, two windows, two callbacks: the meter's window says nothing about the
    scope's sockets."""
    saved: dict[str, object] = {}
    meter = type("Meter", (), {"entered": threading.Event(), "go": threading.Event()})()

    @contextlib.contextmanager
    def scope_connect(**kw):
        saved["scope"] = kw["on_socket"]                    # kept, as a real client keeps its callbacks
        yield FakeSource("hantek", "dso2d15")

    @contextlib.contextmanager
    def meter_connect(**kw):
        saved["meter"] = kw["on_socket"]
        meter.entered.set()                                 # the meter's window is open from here to its end
        if not meter.go.wait(10.0):
            raise AssertionError("the test never let the meter's connect finish")
        yield FakeSource("fluke123", "fluke123")

    w = LogWorker(connect_hantek=scope_connect, connect_fluke=meter_connect).start()
    straggler: WatchedSocket | None = None
    try:
        w.start_log(definition(readings=(ReadingRef("hantek", "ch1.freq"),
                                        ReadingRef("fluke123", "A.main"))), tmp_path / "logs")
        assert meter.entered.wait(10.0), "the meter's connect never reached its own window"

        straggler = WatchedSocket()
        saved["scope"](straggler)                    # the scope's callback, arriving in the meter's window
        assert straggler.shutdowns == 0, "a finished connect's callback shut down a socket of its client"
        assert w._sockets == [], \
            f"a finished connect's socket was taken over in another connect's window: {w._sockets}"
        assert saved["scope"] is not saved["meter"], \
            "both connects were handed the same callback: neither knows whose sockets it names"
    finally:
        try:
            meter.go.set()
            w.stop_log()
            assert w.shutdown(5.0)
        finally:
            if straggler is not None:               # its client would close it; here the test is the client
                straggler.sock.close()
                straggler.peer.close()


class BlockedService:
    """A fake scope that stands still inside one SCPI call, so a test can press Stop with a real RPC in
    flight over a live connection. `hold_next` arms it, `inside` says it happened, `go` lets it finish."""

    def __init__(self) -> None:
        self.inner: FakeTransport | None = None
        self.hold_next = threading.Event()
        self.inside = threading.Event()
        self.go = threading.Event()

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def _stand_still(self) -> None:
        if self.hold_next.is_set():
            self.hold_next.clear()
            self.inside.set()
            if not self.go.wait(10.0):
                raise AssertionError("the test never let this SCPI call finish")

    def query(self, cmd: str) -> str:
        self._stand_still()
        return self.inner.query(cmd)

    def write(self, cmd: str) -> None:
        self._stand_still()
        self.inner.write(cmd)


def test_stop_while_a_row_is_in_flight_lets_the_log_say_goodbye(qtbot, monkeypatch, tmp_path,
                                                                make_service):
    """Stop with a row in flight over a live connection: the socket is the log's client's to close, so the
    read finishes and the client tells the service it is leaving. A worker that shuts the socket down under
    the RPC loses that goodbye, and the service is left finishing the transaction on its own."""
    from metrideck.service import client as client_module

    stuck = BlockedService()

    def factory(resource, ms):
        stuck.inner = FakeTransport()
        stuck.inner.closed = False
        return stuck

    _service, _endpoint = make_service(factory)

    ops: list[str] = []
    real_send = client_module.send_msg

    def send(sock, header, payload=b""):
        ops.append(str(header.get("op")))
        real_send(sock, header, payload)

    monkeypatch.setattr(client_module, "send_msg", send)

    w = LogWorker().start()                                # the real connectors, over a real fake service
    try:
        rec = Recorder(w)
        w.start_log(definition(), tmp_path / "logs")
        qtbot.waitUntil(lambda: w.snapshot() is not None and w.snapshot().rows >= 1, timeout=20_000)

        stuck.hold_next.set()
        assert stuck.inside.wait(10.0), "no SCPI call was in flight to stop in the middle of"
        w.stop_log()
        qtbot.wait(300)                                    # the row is still in flight
        assert rec.finished == [], "Stop cut a row that was still in flight"
        stuck.go.set()

        qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)
        assert rec.finished == ["stopped"]
        assert "bye" in ops, f"the log's client never said goodbye over its socket: {ops}"
        assert "hello" in ops
    finally:
        assert w.shutdown(5.0)


# ---- which instruments the log may open --------------------------------------------------------------------


@pytest.fixture
def empty_registry(tmp_path, monkeypatch):
    """An instrument list of the test's own, written by the test: no meter is in it unless it says so."""
    from metrideck.instruments.registry import instruments_path

    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    return instruments_path()


def write_registry(path, instruments: list[dict]) -> None:
    path.write_text(json.dumps({"format": 1, "instruments": instruments}), encoding="utf-8")


@pytest.mark.parametrize("entry", [None, {"id": "fluke123", "model": "fluke123", "port": None}])
def test_a_meter_the_list_does_not_place_is_never_connected(qtbot, worker, empty_registry, tmp_path,
                                                            entry):
    """L3, for the Log tab: a meter is reached through the service on the port the instrument list gives
    it. An instrument that is not in that list - or is in it without a port - is a clear refusal, never a
    hello the service cannot check, and never a connect of the worker's own."""
    write_registry(empty_registry, [] if entry is None else [entry])

    calls: list[dict] = []

    def connect(**kw):
        calls.append(kw)
        raise AssertionError("a meter with no configured port must not be connected at all")

    w = worker(connect_fluke=connect)
    rec = Recorder(w)
    w.start_log(definition(readings=(ReadingRef("fluke123", "A.main"),)), tmp_path / "logs")

    qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)
    assert calls == [], "the log connected a meter the instrument list does not place"
    assert rec.finished[0].startswith("failed")
    assert "fluke123" in rec.finished[0]
    assert log_files(tmp_path / "logs") == []


def test_a_registered_meter_is_connected_on_the_port_the_list_gives_it(qtbot, worker, bench,
                                                                       empty_registry, tmp_path):
    """The other half of L3: the meter is asked for on exactly the port the instrument list says, so the
    service can compare it with what it has."""
    write_registry(empty_registry, [{"id": "fluke123", "model": "fluke123", "port": "COM9"}])
    w = worker()
    rec = Recorder(w)
    w.start_log(definition(readings=(ReadingRef("fluke123", "A.main"),)), tmp_path / "logs")
    qtbot.waitUntil(lambda: w.snapshot() is not None and w.snapshot().rows >= 1, timeout=10_000)
    w.stop_log()
    qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)
    assert bench.calls["fluke123"]["port"] == "COM9"


def test_a_desk_test_asks_only_its_own_service_folder_what_a_service_has(tmp_path, monkeypatch):
    """Isolation, pinned. The Log tab's `find_instrument` fallback asks a running service what it has, and
    "running" means an endpoint file in `METRIDECK_SERVICE_DIR`. For every desk test that folder is the
    private one of `tests/desk/conftest.py`: the endpoint found here is the one this test wrote, so the
    owner's own service is never asked and never answers."""
    from metrideck.instruments import registry
    from metrideck.service import endpoint as endpoints, launch

    private = tmp_path / "service"
    assert Path(os.environ["METRIDECK_SERVICE_DIR"]) == private

    asked: list = []

    def fake_fetch_status(ep, timeout_s, *, protocol=None):
        asked.append(ep)
        return {"instruments": {"fluke190": {"model": "fluke190", "port": "FAKE190"}}}

    monkeypatch.setattr(launch, "fetch_status", fake_fetch_status)
    endpoints.write_endpoint(endpoints.Endpoint(port=17_777, token="test-only", pid=os.getpid()), private)

    reported = registry.service_reported()
    assert [ep.port for ep in asked] == [17_777]          # this test's endpoint, and no other
    assert reported["fluke190"].port == "FAKE190"         # what a service of the test's own would report


# ---- the log never takes the scope for itself ------------------------------------------------------------


def test_a_gui_log_never_opens_usb_when_the_service_cannot_be_reached(qtbot, monkeypatch, tmp_path):
    """The Log tab asks the service for the scope and holds it for one row at a time, so everyone else keeps
    their turns. A service it cannot reach is the log's ending, in words - never a scope taken directly on
    USB, where that sharing stops working."""
    from metrideck.service import launch
    from metrideck.transport import VisaTransport

    def ensure(*a, **k):
        raise DsoError("the scope service would not start")

    opened: list = []
    monkeypatch.setattr(launch, "ensure_service", ensure)
    monkeypatch.setattr(VisaTransport, "open", classmethod(lambda cls, *a, **k: opened.append(a)))

    w = LogWorker()                                        # the real connector: this test is about it
    w.start()
    try:
        rec = Recorder(w)
        w.start_log(definition(), tmp_path / "logs")
        qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)
        assert rec.finished[0].startswith("failed")
        assert "would not start" in rec.finished[0]
        assert opened == [], "the GUI log opened the scope directly instead of refusing"
        assert log_files(tmp_path / "logs") == []
    finally:
        assert w.shutdown(5.0)


# ---- the log always finishes, and says so once -------------------------------------------------------------


class Unsayable(DsoError):
    """A failure whose own text cannot be formed. Reporting it must not be the thing that stops the log
    from reporting itself."""

    def __str__(self) -> str:
        raise RuntimeError("this failure has no words")


def test_a_callback_that_raises_still_ends_the_log_once(qtbot, worker, bench, tmp_path):
    """A callback raising something no `except Exception` catches - a Ctrl-C on the log's own thread -
    still ends the log: the files are closed, the instrument let go, and the view hears about it once."""
    w = worker()

    def on_row(row: dict) -> None:
        raise KeyboardInterrupt("ctrl-c")

    w._on_row = on_row                                     # the runner's callback, from here on
    rec = Recorder(w)
    w.start_log(definition(), tmp_path / "logs")

    qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)
    assert len(rec.finished) == 1, f"the view heard about this log {len(rec.finished)} times"
    assert bench.sources["hantek"].closed is True          # its instrument was let go
    sidecar = json.loads(log_files(tmp_path / "logs")[0].with_suffix(".json").read_text(encoding="utf-8"))
    assert sidecar["stop_reason"] is not None              # and its files were finalized
    # and the view says the same thing the log says about itself: the runner closed it as interrupted, so
    # "failed: KeyboardInterrupt" beside that sidecar would be one ending reported two different ways
    assert rec.finished[0] == sidecar["stop_reason"] == "interrupted", rec.finished
    assert "ctrl-c" in " ".join(w.snapshot().notices)       # the words are not lost: they are the log's notice


def test_a_write_that_is_interrupted_still_ends_the_log_once(qtbot, worker, bench, tmp_path, monkeypatch):
    """A write interrupted by something no `except Exception` catches - a Ctrl-C landing in the middle of
    one - closes the log's files and tells the view, once: the completion does not depend on the kind of
    exception that happened to be on its way out."""
    from metrideck.datalog.writer import CsvLogWriter

    def interrupted(self, *args, **kwargs):
        raise KeyboardInterrupt("ctrl-c while writing a row")

    monkeypatch.setattr(CsvLogWriter, "commit_row", interrupted)
    w = worker()
    rec = Recorder(w)
    w.start_log(definition(), tmp_path / "logs")

    qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)
    assert len(rec.finished) == 1, f"the view heard about this log {len(rec.finished)} times"
    assert bench.sources["hantek"].closed is True
    csv = log_files(tmp_path / "logs")
    assert len(csv) == 1                                    # the log it started is on disk, finalized
    sidecar = json.loads(csv[0].with_suffix(".json").read_text(encoding="utf-8"))
    assert sidecar["stop_reason"] is not None
    # the exact word the log ended with, not the kind of exception that happened to be on its way out: a
    # Ctrl-C mid-write is an interrupted log in its sidecar and in the window alike
    assert rec.finished[0] == sidecar["stop_reason"] == "interrupted", rec.finished


def test_a_log_that_never_published_its_ending_does_not_report_one(qtbot, worker, bench, tmp_path,
                                                                   monkeypatch, caplog):
    """Ctrl-C in the last sidecar write, after the run reached its row limit: the rows, the journal and the
    last good sidecar are all on disk, and that sidecar says nothing about how the run ended. The window read
    `writer.stop_reason`, which `close` had set before that write, and told the person the log reached its
    limit - an ending its own files never recorded, and one they could never be checked against."""
    from metrideck.datalog import writer as writer_module

    real_atomic = writer_module.write_json_atomic

    def interrupted_final_write(path, data):
        """Only the write that carries an ending: the periodic rewrites and the journal are untouched."""
        if isinstance(data, dict) and data.get("stop_reason") is not None:
            raise KeyboardInterrupt("ctrl-c publishing the ending")
        return real_atomic(path, data)

    monkeypatch.setattr(writer_module, "write_json_atomic", interrupted_final_write)
    w = worker()
    rec = Recorder(w)
    with caplog.at_level(logging.WARNING, logger="metrideck.desk"):
        w.start_log(definition(max_rows=3), tmp_path / "logs")
        qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)
    assert len(rec.finished) == 1, f"the view heard about this log {len(rec.finished)} times"
    csv = log_files(tmp_path / "logs")
    assert len(csv) == 1
    sidecar = json.loads(csv[0].with_suffix(".json").read_text(encoding="utf-8"))
    assert sidecar["stop_reason"] is None, "the last good sidecar was overwritten"
    assert sidecar["rows"] >= 1                        # the rows it did write are still there
    assert rec.finished[0] != "rows", rec.finished     # the limit it reached is not what its files say
    assert rec.finished[0].startswith("failed") and "ctrl-c" in rec.finished[0], rec.finished
    said = [r.getMessage() for r in caplog.records if "never got" in r.getMessage()]
    assert said == ["log: ended as rows, which its sidecar never got: ctrl-c publishing the ending"], said


def test_a_log_whose_ending_reached_the_disk_reports_that_ending(qtbot, worker, bench, tmp_path,
                                                                monkeypatch, caplog):
    """The other side of the same write: Ctrl-C a moment after the replacement, when the new sidecar - ending
    and all - is the file on disk. The writer's own `stop_reason` was still nothing, so the window reported a
    publication failure and the log line claimed the sidecar never got an ending it had just got. What the
    files say is what the window says; the interruption is still said out loud."""
    from metrideck.datalog import writer as writer_module

    real_atomic = writer_module.write_json_atomic

    def interrupted_after_the_write(path, data):
        real_atomic(path, data)                     # this write, replacement included, really happened
        if isinstance(data, dict) and data.get("stop_reason") is not None:
            raise KeyboardInterrupt("ctrl-c after the replacement")

    monkeypatch.setattr(writer_module, "write_json_atomic", interrupted_after_the_write)
    w = worker()
    rec = Recorder(w)
    with caplog.at_level(logging.WARNING, logger="metrideck.desk"):
        w.start_log(definition(max_rows=3), tmp_path / "logs")
        qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)
    assert len(rec.finished) == 1, f"the view heard about this log {len(rec.finished)} times"
    csv = log_files(tmp_path / "logs")
    assert len(csv) == 1
    sidecar = json.loads(csv[0].with_suffix(".json").read_text(encoding="utf-8"))
    assert sidecar["stop_reason"] == "rows", "the replacement did not land, and this test lost its meaning"
    assert rec.finished[0] == "rows", f"the window disagreed with the log's own sidecar: {rec.finished}"
    said = [r.getMessage() for r in caplog.records if "ended as" in r.getMessage()]
    assert said == ["log: ended as rows: ctrl-c after the replacement"], said
    assert not [r.getMessage() for r in caplog.records if "never got" in r.getMessage()], \
        "the log line claimed an ending had not been published when it had"


def test_a_published_failure_is_reported_as_published_when_an_interrupt_follows_it(qtbot, tmp_path,
                                                                                    monkeypatch, caplog):
    """The scope service goes away mid-log, so the run ends as L11 says - `failed: lost connection to
    hantek` - and that ending reaches the sidecar. Ctrl-C then lands just after the replacement. The window
    used to take the published reason, see that it starts with `failed:`, and swap in the interruption's own
    words, so the window said one failure and the sidecar and journal another. The published ending is what
    the window says; the interruption is said in the notice and the warning."""
    from metrideck.datalog import writer as writer_module
    from metrideck.errors import ServiceGone

    class GoneSource(FakeSource):
        def read(self, readings):
            self.reads += 1
            if self.reads >= 2:
                raise ServiceGone("the scope service closed the connection")
            return {name: (1.5, None) for name in readings}

    real_atomic = writer_module.write_json_atomic

    def interrupted_after_the_write(path, data):
        real_atomic(path, data)
        if isinstance(data, dict) and data.get("stop_reason") is not None:
            raise KeyboardInterrupt("ctrl-c after the replacement")

    monkeypatch.setattr(writer_module, "write_json_atomic", interrupted_after_the_write)
    w = LogWorker(connect_hantek=connector(GoneSource("hantek", "dso2d15"))).start()
    try:
        rec = Recorder(w)
        with caplog.at_level(logging.WARNING, logger="metrideck.desk"):
            w.start_log(definition(max_rows=5), tmp_path / "logs")
            qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)
    finally:
        w.shutdown()
    csv = log_files(tmp_path / "logs")
    assert len(csv) == 1
    sidecar = json.loads(csv[0].with_suffix(".json").read_text(encoding="utf-8"))
    assert sidecar["stop_reason"] == "failed: lost connection to hantek", sidecar["stop_reason"]
    assert rec.finished == ["failed: lost connection to hantek"], \
        f"the window disagreed with the log's own sidecar: {rec.finished}"
    said = [r.getMessage() for r in caplog.records if "ended as" in r.getMessage()]
    assert said == ["log: ended as failed: lost connection to hantek: ctrl-c after the replacement"], said


def test_a_failure_that_cannot_be_described_still_ends_the_log_once(qtbot, worker, bench, tmp_path):
    """A failure whose text cannot be formed is reported by its kind, and the log still finishes, once:
    the completion does not depend on the reporting having worked."""

    def refuse(**kw):
        raise Unsayable()

    w = worker(connect_hantek=refuse)
    rec = Recorder(w)
    w.start_log(definition(), tmp_path / "logs")

    qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)
    assert len(rec.finished) == 1
    assert rec.finished[0].startswith("failed")
    assert "Unsayable" in rec.finished[0]
    assert w.snapshot().finished == rec.finished[0]


class InterruptingWhileDescribed(DsoError):
    """A failure that throws something of its own on the way to being described. Reporting it must not
    turn into the log saying it stopped when nobody asked it to."""

    def __str__(self) -> str:
        raise KeyboardInterrupt("ctrl-c while asking what went wrong")


def test_a_failure_that_interrupts_its_own_description_is_still_a_failure(qtbot, worker, tmp_path, caplog):
    """A failure is a failure before it has words: the reason is settled from what the exception *is*, and
    then one safely formed message is used for the notice, the warning and the reason alike. A `__str__`
    that raises - even a Ctrl-C of its own - cannot leave a log that was never stopped saying "stopped"."""
    import logging

    def refuse(**kw):
        raise InterruptingWhileDescribed()

    w = worker(connect_hantek=refuse)
    rec = Recorder(w)
    with caplog.at_level(logging.WARNING, logger="metrideck.desk"):
        w.start_log(definition(), tmp_path / "logs")
        qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)

    assert len(rec.finished) == 1, f"the view heard about this log {len(rec.finished)} times"
    assert rec.finished[0] == "failed: InterruptingWhileDescribed", rec.finished[0]
    assert w.snapshot().finished == rec.finished[0]
    assert w.snapshot().notices == ("InterruptingWhileDescribed",)     # the view is told in the same words
    said = [r.getMessage() for r in caplog.records if "could not start" in r.getMessage()]
    assert said == ["log: could not start: InterruptingWhileDescribed"], said


def test_a_stop_that_arrives_with_a_startup_failure_is_still_a_failure(qtbot, worker, tmp_path):
    """A Stop and an instrument that will not open can arrive in the same moment, and the log ends once. The
    window must not use the Stop to explain a failure it did not cause: `stopped` means the person stopped
    it, so a meter that was not there is a failure whatever else was happening at the time."""

    def refuse(**kw):
        w.stop_event.set()                        # a Stop that lands while this connect is failing
        raise DsoError("could not open COM6: no meter there")

    w = worker(connect_hantek=refuse)
    rec = Recorder(w)
    w.start_log(definition(), tmp_path / "logs")

    qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)
    assert rec.finished[0].startswith("failed"), rec.finished
    assert "no meter there" in rec.finished[0], rec.finished
    assert w.snapshot().finished == rec.finished[0]


class BoundaryQueue(deque):
    """The notice queue, gated at the moment a look copies it: the test decides when that copy finishes,
    which is exactly where a publication lands if the copy and the clearing of the wake flag are two
    operations rather than one."""

    def __init__(self, entered: threading.Event, release: threading.Event, items=()) -> None:
        super().__init__(items)
        self.entered, self.release = entered, release

    def __iter__(self):
        self.entered.set()
        if not self.release.wait(10.0):
            raise AssertionError("the test never let the look finish")
        return super().__iter__()


class WitnessLock:
    """The worker's lock, handed on in order: a thread parked outside it gets the lock next, before the
    thread that just let go of it can take it back. That is what puts a publication exactly between the
    copy and the clear of a look that does those two things separately - and it says when a thread is
    parked there, which is how the test knows the moment has come."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._holder: int | None = None
        self._queue: deque[int] = deque()
        self.any_waiting = threading.Event()

    def __enter__(self):
        me = threading.get_ident()
        with self._cond:
            if self._holder is not None or self._queue:
                self.any_waiting.set()
                self._queue.append(me)
                while self._holder is not None or self._queue[0] != me:
                    if not self._cond.wait(10.0):
                        raise AssertionError("the worker's lock never came free")
                self._queue.popleft()
            self._holder = me
        return self

    def __exit__(self, *exc) -> bool:
        with self._cond:
            self._holder = None
            self._cond.notify_all()
        return False


def test_a_notice_published_at_the_looks_boundary_still_wakes_the_view(qtbot, tmp_path):
    """The copy of the notices and the clearing of the wake flag are one locked operation.

    A publication is placed exactly where a two-step look - copy under one lock, wake flag cleared under
    another - would leave room for one: the look is held at the moment it copies, and the publisher is
    parked outside the lock it needs to get in. A split look would take that publication's wake-up with
    the flag - the flag was already set when the publication asked, and the look clears it afterwards -
    and the view would never hear of it. One operation means the publication either came with what the
    view took or it wakes the view again. Wake-ups are counted as the worker sends them, from whatever
    thread, because a wake-up the GUI has not gotten round to answering is still a wake-up sent."""
    source = FakeSource("hantek", "dso2d15", failing="no signal")
    w = LogWorker(connect_hantek=connector(source)).start()
    entered, release = threading.Event(), threading.Event()    # the gate the look is held at
    helpers: list[threading.Thread] = []                       # the look, and the publisher at its boundary
    try:
        sent: list[int] = []
        w.pending.connect(lambda: sent.append(len(sent)), Qt.DirectConnection)
        w.start_log(definition(readings=many_readings(1)), tmp_path / "logs")
        qtbot.waitUntil(lambda: w.snapshot() is not None and w.snapshot().notice_events >= 1,
                        timeout=15_000)

        parks_before = source.parks                         # nothing but this test publishes from here on:
        source.release.clear()                    # ... and the producer's next read says so by standing still
        qtbot.waitUntil(lambda: source.parks > parks_before, timeout=15_000)

        w._notices = BoundaryQueue(entered, release, w._notices)
        w._lock = WitnessLock()

        taken: list = []
        helpers.append(threading.Thread(target=lambda: taken.append(w.take()), daemon=True))
        helpers[-1].start()
        assert entered.wait(10.0), "the look never reached the notices it copies"
        helpers.append(threading.Thread(target=w._notice, args=("published at the boundary",),
                                        daemon=True))
        helpers[-1].start()
        assert w._lock.any_waiting.wait(10.0), "the publication never reached the look's boundary"
        seen = len(sent)
        release.set()                                       # the look copies, clears the flag, lets go

        qtbot.waitUntil(lambda: bool(taken) and taken[0] is not None, timeout=5_000)
        assert "published at the boundary" not in taken[0].notices      # it arrived after the copy
        qtbot.waitUntil(lambda: len(sent) > seen, timeout=5_000)
        qtbot.waitUntil(lambda: any("boundary" in n for n in w.take().notices), timeout=5_000)
    finally:
        release.set()                                       # a look held at the copy is let go ...
        source.release.set()
        stuck = []
        for helper in helpers:                              # ... and every started helper is waited for
            if helper.ident is not None:
                helper.join(10.0)
                if helper.is_alive():
                    stuck.append(helper.name)
        w.stop_log()                                        # the worker is shut down whatever they did
        assert w.shutdown(5.0)
        assert not stuck, f"helpers still running after the test: {stuck}"


def test_a_snapshot_never_consumes_what_the_view_has_not_taken(qtbot, worker, tmp_path):
    """`snapshot()` is for asking, `take()` is for looking: a diagnostic look must not eat the notices the
    view has not seen yet, nor the count of what it missed."""
    source = FakeSource("hantek", "dso2d15", failing="no signal")
    w = LogWorker(connect_hantek=connector(source)).start()
    try:
        w.start_log(definition(readings=many_readings()), tmp_path / "logs")
        qtbot.waitUntil(lambda: w.snapshot() is not None and w.snapshot().rows >= 2, timeout=15_000)
        w.stop_log()
        qtbot.waitUntil(lambda: w.snapshot().finished is not None, timeout=10_000)

        first = w.snapshot()
        again = w.snapshot()
        assert again.notices == first.notices, "a diagnostic look consumed the view's notices"
        assert again.dropped == first.dropped
        assert again.notice_events == first.notice_events

        taken = w.take()
        assert taken.notices == first.notices              # what the view sees is what was queued
        assert w.take().notices == (), "the same notices were handed over twice"
        assert taken.dropped + len(taken.notices) == taken.notice_events
    finally:
        w.stop_log()
        assert w.shutdown(5.0)


def test_data_that_arrives_after_a_take_wakes_the_view_again(qtbot, worker, tmp_path):
    """The wake flag and the data it promises are taken in one locked operation: notices that arrive after
    the view has looked set the flag again, so nothing is ever cleared away without being shown."""
    source = FakeSource("hantek", "dso2d15", failing="no signal")
    w = LogWorker(connect_hantek=connector(source)).start()
    try:
        rec = Recorder(w)
        w.start_log(definition(readings=many_readings()), tmp_path / "logs")
        qtbot.waitUntil(lambda: w.snapshot() is not None and w.snapshot().notice_events >= 2,
                        timeout=15_000)

        taken = w.take()                                   # the view has taken everything there was
        seen = len(rec.wakeups)
        qtbot.waitUntil(lambda: w.snapshot().notice_events > taken.notice_events, timeout=15_000)
        assert len(rec.wakeups) > seen, "notices that arrived after the look left no wake-up behind"
    finally:
        w.stop_log()
        assert w.shutdown(5.0)


def test_logged_waveform_carries_device_math(qtbot, worker, tmp_path):
    from metrideck.records.library import Library

    mul = {"id": "M1", "expr": {"op": "mul", "args": [{"ch": 1}, {"ch": 2}]}}
    library = Library(tmp_path / "captures")
    asked: list[str] = []
    w = worker(library=library, math_for=lambda ident: asked.append(ident) or [mul])
    rec = Recorder(w)
    w.start_log(definition(waveform_every=2, max_rows=4), tmp_path / "logs")
    qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)
    records = library.list_captures()
    assert records and all(r.math == [mul] for r in records)
    assert set(asked) == {"hantek"}
