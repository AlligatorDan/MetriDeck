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
import os
import socket
import threading
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from freescope.datalog.definition import LogDefinition, ReadingRef  # noqa: E402
from freescope.desk.log_worker import LogWorker  # noqa: E402
from freescope.errors import DsoError  # noqa: E402
from freescope.fake import FakeTransport  # noqa: E402

from .conftest import make_capture  # noqa: E402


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
    is how a test catches a Stop arriving while a row is in flight."""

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
        if not self.release.wait(10.0):
            raise AssertionError("the test never let this read finish")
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
    from freescope.instruments.models import MODELS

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
    assert kw["kind"] == "gui" and kw["share"] is True and kw["name"] == "FreeScope log"
    assert kw["cancel"] is w.stop_event
    assert bench.calls["hantek"]["on_socket"] == w._track   # its sockets are the worker's to close
    assert bench.sources["hantek"].closed is True           # the log ended, and its instrument with it


def test_waveforms_land_in_the_log_group(qtbot, worker, tmp_path):
    """`waveform_every` rows: each capture is saved through the window's Library as part of the log's own
    group, which is how the Library can say which waveform came from which log."""
    from freescope.desk.library import Library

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
    assert took < 0.8, f"Stop answered {took:.2f} s after the read let go"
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
    from freescope.service import launch

    if where == "discovery":
        monkeypatch.setattr(launch, "ensure_service", stall)
    elif where == "hello":
        from freescope.instruments.fluke import remote
        from freescope.service.client import RemoteTransport
        from freescope.service.endpoint import Endpoint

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
    from freescope.instruments.registry import instruments_path

    monkeypatch.setenv("FREESCOPE_INSTRUMENTS", str(tmp_path / "instruments.json"))
    instruments_path().write_text(json.dumps({"format": 1, "instruments": [
        {"id": "fluke123", "model": "fluke123", "port": "COM6"}]}), encoding="utf-8")


@pytest.mark.parametrize("instrument", ["hantek", "fluke123"])
@pytest.mark.parametrize("where", ["discovery", "hello"])
def test_stop_during_startup(qtbot, monkeypatch, tmp_path, meter_registry, instrument, where):
    """Stop arrives while the instruments are still being connected: the log ends within a second, with
    nothing written and every socket of that connect closed, no service started and no port opened."""
    stall = stalled(monkeypatch, where)
    opened = []
    from freescope.transport import VisaTransport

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
    only closed it (what the instrument's own client does at the end of a log)."""

    def __init__(self) -> None:
        self.sock, self.peer = socket.socketpair()
        self.shutdowns = 0
        self.closed = False

    def shutdown(self, how: int) -> None:
        self.shutdowns += 1
        self.sock.shutdown(how)

    def close(self) -> None:
        self.closed = True
        self.sock.close()

    def __getattr__(self, name):
        return getattr(self.sock, name)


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
    from freescope.service import client as client_module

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
    from freescope.instruments.registry import instruments_path

    monkeypatch.setenv("FREESCOPE_INSTRUMENTS", str(tmp_path / "instruments.json"))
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


# ---- the log never takes the scope for itself ------------------------------------------------------------


def test_a_gui_log_never_opens_usb_when_the_service_cannot_be_reached(qtbot, monkeypatch, tmp_path):
    """The Log tab asks the service for the scope and holds it for one row at a time, so everyone else keeps
    their turns. A service it cannot reach is the log's ending, in words - never a scope taken directly on
    USB, where that sharing stops working."""
    from freescope.service import launch
    from freescope.transport import VisaTransport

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
    assert rec.finished[0].startswith("failed")
    assert "ctrl-c" in rec.finished[0]
    assert bench.sources["hantek"].closed is True          # its instrument was let go
    sidecar = json.loads(log_files(tmp_path / "logs")[0].with_suffix(".json").read_text(encoding="utf-8"))
    assert sidecar["stop_reason"] is not None              # and its files were finalized


def test_a_write_that_is_interrupted_still_ends_the_log_once(qtbot, worker, bench, tmp_path, monkeypatch):
    """A write interrupted by something no `except Exception` catches - a Ctrl-C landing in the middle of
    one - closes the log's files and tells the view, once: the completion does not depend on the kind of
    exception that happened to be on its way out."""
    from freescope.datalog.writer import CsvLogWriter

    def interrupted(self, *args, **kwargs):
        raise KeyboardInterrupt("ctrl-c while writing a row")

    monkeypatch.setattr(CsvLogWriter, "commit_row", interrupted)
    w = worker()
    rec = Recorder(w)
    w.start_log(definition(), tmp_path / "logs")

    qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)
    assert len(rec.finished) == 1, f"the view heard about this log {len(rec.finished)} times"
    assert rec.finished[0].startswith("failed")
    assert "ctrl-c while writing a row" in rec.finished[0]
    assert bench.sources["hantek"].closed is True
    csv = log_files(tmp_path / "logs")
    assert len(csv) == 1                                    # the log it started is on disk, finalized
    sidecar = json.loads(csv[0].with_suffix(".json").read_text(encoding="utf-8"))
    assert sidecar["stop_reason"] is not None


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
