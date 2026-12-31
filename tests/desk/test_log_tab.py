"""The Log tab and its worker: a log started from the desk, and a Stop that answers at once.

No test here touches the bench. `LogWorker` connects through the service like the CLI does, so every
test either hands the worker its own fake connectors or stops a real connect inside
`launch.ensure_service` / `hello` with a socket the worker can close. And the two low-level openers are
refused for this whole module, as they are in `tests/datalog`: a red test once went looking for real
USB and a real COM port.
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

from PySide6.QtCore import QObject, Qt, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox  # noqa: E402

from metrideck.datalog.definition import LogDefinition, ReadingRef  # noqa: E402
from metrideck.records import library as library_mod  # noqa: E402
from metrideck.config import DeskConfig  # noqa: E402
from metrideck.records.library import Library  # noqa: E402
from metrideck.desk import log_tab as log_tab_mod  # noqa: E402
from metrideck.desk.log_tab import MAX_VIEW_NOTICES, STOP_ROWS, LogTab  # noqa: E402
from metrideck.desk.log_worker import MAX_NOTICES, LogState, LogWorker, notice_text  # noqa: E402
from metrideck.errors import DsoError  # noqa: E402
from metrideck.instruments.models import MODELS  # noqa: E402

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
    is how a test catches a Stop arriving while a row is in flight. A read that has to wait counts itself
    in `parks`, and a read that got through counts itself in `answered`: a test that closes the gate and
    then waits for `parks` to move knows exactly which read is standing there, and knows how many rows the
    log published, without asking the worker or guessing from timing."""

    def __init__(self, ident: str, model: str, *, failing: str | None = None,
                 gated: bool = False, park_at: int | None = None) -> None:
        self.id = ident                                    # noqa: A003 - the Source protocol's name
        self.model = model
        self.failing = failing
        self.park_at = park_at                             # this read (1-based) closes the gate itself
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
        if self.reads == self.park_at:
            self.release.clear()                           # the source stops here, whatever the clock says
        if not self.release.is_set():
            self.parks += 1                                # this read is the one the gate is holding
            if not self.release.wait(60.0):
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


def await_witness(condition, why: str, timeout: float = 15.0) -> None:
    """Wait for the log's own thread to report something - and wait without letting Qt run.

    `qtbot.waitUntil` pumps the event loop, which would let the tab's own drain timer go and empty the
    queue a test is about to look at. So this watches the witness the producer leaves itself, and fails
    with what it was waiting for rather than hanging."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out waiting for {why}")
        time.sleep(0.005)


def many_readings(count: int = 20) -> tuple[ReadingRef, ...]:
    """Both channels, several items each: one failed row publishes one warning per reading, which is how
    these tests fill a queue faster than a GUI can empty it."""
    return tuple(ReadingRef("hantek", name) for name in MODELS["dso2d15"].readings[:count])


class Recorder:
    """What a worker said, and when.

    Connected with an explicit direct connection, so this counts what the worker thread *emitted* - not what
    the GUI got round to answering - which is the only way a stalled GUI can be measured at all."""

    def __init__(self, worker: LogWorker) -> None:
        self.finished: list[str] = []
        self.finished_at: float | None = None
        self.wakeups: list[float] = []
        worker.finished.connect(self._finished, Qt.DirectConnection)
        worker.pending.connect(self._wakeup, Qt.DirectConnection)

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
    group, which is how the Library can say which log a waveform came from."""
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
    # and the group says which file that log is: the Library can name the log's folder without guessing it
    assert all(Path(rec.group["log"]).name == f"{stem}.csv" for rec in records)


def test_a_waveform_that_lost_its_metadata_is_a_notice_and_not_a_success(qtbot, worker, tmp_path, monkeypatch):
    """The desk's log saves its waveforms through the same Library, so the same failure has to reach the same
    places: the log's own journal, on the line after the waveform it belongs to, with the warning the Library
    gave - never a plain `waveform` note that says nothing is missing."""
    library = Library(tmp_path / "captures")
    monkeypatch.setattr(library_mod, "_write_sidecar",
                        lambda _rec: (_ for _ in ()).throw(OSError(13, "denied")))
    w = worker(library=library)
    rec = Recorder(w)
    out = tmp_path / "logs"
    w.start_log(definition(waveform_every=2, max_rows=3), out)
    qtbot.waitUntil(lambda: bool(rec.finished), timeout=10_000)

    npzs = sorted((tmp_path / "captures").glob("*.npz"))
    assert npzs, "the capture was thrown away with its metadata"
    assert not npzs[0].with_suffix(".json").exists()            # the metadata is what failed
    events = [json.loads(line) for line in
              log_files(out)[0].with_suffix(".events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [e["kind"] for e in events if e["kind"] in ("waveform", "warning")] == ["waveform", "warning"]
    warning = [e for e in events if e["kind"] == "warning"][0]
    assert warning["npz"] == npzs[0].name and "sidecar" in warning["reason"], warning
    assert notice_text("warning", warning).startswith("warning row"), notice_text("warning", warning)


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


# ---- deliveries to the GUI stay bounded -----------------------------------------------------------------


def test_pending_data_stays_bounded(qtbot, tmp_path):
    """Rows and warnings faster than the GUI drains them: the worker keeps the latest row and at most
    100 notices, and counts what it dropped instead of holding it."""
    source = FakeSource("hantek", "dso2d15", failing="the scope is held by someone else")
    w = LogWorker(connect_hantek=connector(source)).start()
    try:
        rec = Recorder(w)
        w.start_log(definition(readings=many_readings()), tmp_path / "logs")
        qtbot.waitUntil(lambda: w.snapshot() is not None and w.snapshot().rows >= 8, timeout=15_000)

        snap = w.snapshot()
        assert len(snap.notices) <= 100
        assert snap.dropped + len(snap.notices) == snap.notice_events
        assert snap.dropped > 0, "nothing was dropped: the queue is not bounded"
        assert snap.row is not None and snap.row["row"] == snap.rows - 1
        assert len(rec.wakeups) <= 1, "a wake-up was queued for every row instead of one in total"
    finally:
        w.stop_log()
        assert w.shutdown(5.0)


@pytest.mark.parametrize("stall_s", [0.3, 1.5])
def test_stalled_gui_bounded_queue(qtbot, tmp_path, monkeypatch, stall_s):
    """A GUI that answers nothing through a short or long stall, with a log outrunning its queue the whole time.

    The log is standing at its first read - its gate closed - before the GUI thread stops answering
    anything, and it is standing at a read again, this one held by the gate the test closed, when the view
    is looked at again: what the person sees then is ordinary delivery, not a closing drain. During the
    stall the worker still wakes the view - a busy view is not a view that hears nothing - but never more
    than once; what the worker holds is one row plus `MAX_NOTICES` notices and the count of everything
    else; and the notice lines the panel shows, together with the number it prints for the rest, account
    for every notice the source says it published - a count the source keeps itself, read by read."""
    from metrideck.desk import log_tab as log_tab_module

    max_view = 160  # smaller than production 500 so overflow hits quickly without waiting 14 s
    monkeypatch.setattr(log_tab_module, "MAX_VIEW_NOTICES", max_view)
    config = DeskConfig(path=tmp_path / "cfg.json")
    config.logs_dir = tmp_path / "logs"
    library = Library(tmp_path / "captures")
    readings = len(MODELS["dso2d15"].readings)
    # The source lets nine rows through and then stands still at its tenth read, by itself: the log stays
    # live and can never run on to its row limit, however late the GUI thread comes back. Nine rows of
    # failed readings overflow the worker's queue several times over.
    park_at = 10
    source = FakeSource("hantek", "dso2d15", failing="no signal", gated=True, park_at=park_at)
    w = LogWorker(connect_hantek=connector(source)).start()
    # Every notice the runner hands the worker, in order - its readings' warnings and any "late" notes a
    # slow machine adds alike. This is what the log published, recorded before the queue under test.
    said: list[str] = []
    hand_on = w._on_notice
    w._on_notice = lambda kind, event: (said.append(notice_text(kind, event)), hand_on(kind, event))
    try:
        sent: list[int] = []                        # every wake-up, counted as the worker sends it
        w.pending.connect(lambda: sent.append(len(sent)), Qt.DirectConnection)
        tab = LogTab(library, config, w)
        tab.set_instruments([("hantek", "dso2d15")])
        for ref in many_readings(readings):                          # every reading the scope has
            tab.reading_checks[str(ref)].setChecked(True)
        tab.interval_spin.setValue(0.2)                                # the fastest the tab allows
        tab.stop_combo.setCurrentIndex(STOP_ROWS)                      # "For a number of rows"
        tab.rows_spin.setValue(24)                                     # ... enough rows to overflow max_view too
        tab.name_edit.setText("Stalled")
        tab.start_button.click()

        await_witness(lambda: source.parks == 1, "the log's first read to reach its gate")
        woke_before = len(sent)             # wake accounting is armed before that read is let through
        source.release.set()                # reads answer as they come, until the source stops itself
        time.sleep(stall_s)                     # the GUI thread answers nothing at all, for at least this long
        # ... and for as much longer as it takes the source to stand at its own gate: a witness the source
        # leaves itself, waited for without letting Qt run, never a guess at how much a second gets done.
        await_witness(lambda: source.parks == 2, f"the log's read {park_at} to stand at its gate", 60.0)
        woke = len(sent) - woke_before          # the whole window nobody drained: first read to parked read
        assert woke >= 1, f"the log published through a {stall_s} s stall and the view was woken not once"
        assert woke <= 1, f"{woke} wake-ups queued during a {stall_s} s stall"
        rows_published = source.answered                      # reads that got through, and said their say
        assert rows_published == park_at - 1
        published = len(said)
        assert published >= rows_published * readings        # one warning per reading per row, at least
        assert published > MAX_NOTICES, f"only {published} notices: the queue never overflowed"

        stalled = w.snapshot()                        # what the worker held while nobody looked
        assert stalled.finished is None, "the log ended during the stall: nothing is live to check"
        assert stalled.rows == rows_published, f"the log ran {stalled.rows} rows, the source {rows_published}"
        assert stalled.notice_events == published, "the log did not say what the runner published"
        assert len(stalled.notices) <= MAX_NOTICES
        assert stalled.dropped == stalled.notice_events - len(stalled.notices)
        assert list(stalled.notices) == said[-len(stalled.notices):], \
            "the worker did not keep the newest of what the runner published"

        # The view comes back on its own - the worker's wake-up, the tab's timer, one look at a time - and
        # while the log still runs its panel accounts for every notice the source has published.
        qtbot.waitUntil(lambda: tab.row_count() == rows_published, timeout=10_000)
        assert w.snapshot().finished is None, "the log ended before the view caught up: this is a closing look"
        assert tab.latest_row() == rows_published - 1              # the newest row it was given, still logging
        assert tab.rows_label.text() == f"{tab.row_count()} rows"
        shown, printed = _shown(tab), _printed_missed(tab)
        assert printed is not None and printed > 0, "the view says it missed nothing"
        assert len(shown) + printed == published, \
            f"the panel accounts for {len(shown) + printed} notices, and the log published {published}"
        # What the view has is the tail of what the source published during the stall: the queue holds
        # `MAX_NOTICES` and dropped the rest before they ever got here, and nothing more can arrive while
        # the source stands at its gate.
        assert len(shown) == len(stalled.notices), "the view is not showing the whole tail the worker held"
        assert len(shown) <= max_view
        assert shown == said[-len(shown):], \
            "the panel's lines are not, in order, the last notices the log published"
        assert any("more" in line for line in tab.notice_lines())  # the missed ones are said out loud

        # Then the log ends by itself, on its row limit, and the panel still accounts for all of it.
        source.release.set()
        qtbot.waitUntil(lambda: w.snapshot().finished == "rows", timeout=30_000)
        final = w.snapshot()
        assert final.rows == 24, f"the log ended after {final.rows} rows"
        qtbot.waitUntil(lambda: tab.row_count() == final.rows, timeout=10_000)
        assert tab.latest_row() == final.rows - 1                  # the newest row, not the one it missed
        assert len(tab.held_notices()) <= max_view                 # the list is bounded, and says the rest
        shown, printed = _shown(tab), _printed_missed(tab)
        assert final.notice_events == len(said), "the log did not say what the runner published"
        assert len(shown) + printed == len(said), \
            f"the panel accounts for {len(shown) + printed} of the {len(said)} this log said"
        assert shown == said[-len(shown):], "the panel's lines are not the last the log published"
        assert len(shown) == max_view - 1      # the list is full, and its summary line takes a slot
    finally:
        source.release.set()
        w.stop_log()
        assert w.shutdown(5.0)


def test_repeated_drains_never_repeat_a_notice(qtbot, tmp_path):
    """Looking again must not add the log's notices a second time. The view's list is what the log said, and
    the "more" line counts only what it never got: five notices looked at four times are still five."""
    config = DeskConfig(path=tmp_path / "cfg.json")
    config.logs_dir = tmp_path / "logs"
    library = Library(tmp_path / "captures")
    source = FakeSource("hantek", "dso2d15", failing="no signal")
    w = LogWorker(connect_hantek=connector(source)).start()
    try:
        tab = LogTab(library, config, w)
        w.start_log(definition(max_rows=5), tmp_path / "logs")      # one reading: one notice per row
        qtbot.waitUntil(lambda: w.snapshot().finished is not None, timeout=15_000)
        total = w.snapshot().notice_events

        for _ in range(4):
            tab.drain()
        shown = [line for line in tab.notice_lines() if "more (" not in line]
        assert len(shown) == total, f"the view listed {len(shown)} lines for {total} notices: a drain repeated them"
        unread = [line for line in shown if not line.startswith("late row ")]     # a busy computer adds those
        assert len(unread) == 5, f"this log said {unread}, not one per row"
        assert tab.held_notices() == shown
        assert tab.notices_missed() == 0
        assert "more (" not in "\n".join(tab.notice_lines())
    finally:
        w.stop_log()
        assert w.shutdown(5.0)


def test_notices_capped(qtbot, tmp_path):
    """The tab's own list stops at 500 notices and says where the rest are: the log's journal keeps them.
    (The worker's much smaller cap - 100 notices handed over at a time - is `test_pending_data_stays_bounded`.)"""
    config = DeskConfig(path=tmp_path / "cfg.json")
    library = Library(tmp_path / "captures")

    class Talkative(QObject):
        """A worker whose log said far more than the view can hold."""

        finished = Signal(str)
        pending = Signal()

        def is_logging(self) -> bool:
            return True

        def snapshot(self):
            return type("Snap", (), {
                "rows": 600, "row": {"row": 599, "time": "2026-12-02T04:23:43.000+00:00",
                                     "elapsed_s": 120.0, "values": {"hantek.ch1.freq": 1.0}},
                "notices": [f"row {n}: no reading" for n in range(600)],
                "dropped": 0, "elapsed_s": 120.0, "finished": None, "notice_events": 600})()

        def take(self):
            """The one look: this stub's whole tail, once."""
            return self.snapshot()

    tab = LogTab(library, config, Talkative())
    tab.set_instruments([("hantek", "dso2d15")])
    tab.drain()
    lines = tab.notice_lines()
    assert len(lines) <= 500
    assert any("journal" in line for line in lines)


class ScriptedWorker(QObject):
    """A log worker that hands over exactly what the test scripted, one look at a time: the notices this
    look brings, how many the worker's own queue had already dropped, and how many this log has said in
    all. What the view makes of each look is then a matter of arithmetic the test can do on its own."""

    finished = Signal(str)
    pending = Signal()

    def __init__(self, looks: list[LogState]) -> None:
        super().__init__()
        self.looks = list(looks)
        self._last = looks[-1] if looks else None

    def is_logging(self) -> bool:
        return True

    def take(self):
        return self.looks.pop(0) if self.looks else None

    def snapshot(self):
        return self._last


def _look(count: int, dropped: int, total: int) -> LogState:
    """One look at a log that has said `total` notices, `dropped` of them before they ever reached the
    view, and is now handing over `count` of them."""
    return LogState(rows=total, row={"row": total - 1, "time": "2026-12-02T04:23:43.000+00:00",
                                     "elapsed_s": 120.0, "values": {"hantek.ch1.freq": 1.0}},
                    notices=tuple(f"row {n}: no reading" for n in range(total - count, total)),
                    dropped=dropped, notice_events=total, elapsed_s=120.0, finished=None)


def _printed_missed(tab: LogTab) -> int | None:
    """The number the panel actually prints on its "more" line, or None when there is no such line."""
    for line in tab.notice_lines():
        if "more (" in line:
            return int(line.split("more (")[0].split()[-1])
    return None


def _shown(tab: LogTab) -> list[str]:
    """The notice lines on screen: what the panel shows, with its own "more" line left out."""
    return [line for line in tab.notice_lines() if "more (" not in line]


def test_a_full_panel_with_nothing_missed_shows_every_notice(qtbot, tmp_path):
    """Exactly the list's own capacity, and nothing dropped: there is nothing to summarise, so the summary
    slot is not taken and all 500 notices are on screen. A list that trims a notice to make room for a line
    saying nothing has thrown one away for nothing."""
    config = DeskConfig(path=tmp_path / "cfg.json")
    tab = LogTab(Library(tmp_path / "captures"), config, ScriptedWorker([_look(500, 0, 500)]))
    tab.set_instruments([("hantek", "dso2d15")])
    tab.drain()

    shown = _shown(tab)
    assert len(shown) == MAX_VIEW_NOTICES, f"the panel shows {len(shown)} of the 500 it was given"
    assert _printed_missed(tab) is None, f"the panel summarises a notice nobody missed: {tab.notice_lines()[0]}"
    assert tab.notice_lines() == shown                  # no extra line of any kind
    assert tab.notices_missed() == 0
    assert tab.held_notices() == shown                  # holding them and showing them are the same thing


def test_the_more_line_counts_the_notice_its_own_line_hides(qtbot, tmp_path):
    """A list 500 long and a log that said 501: the "more" line takes a slot in that list, so the number it
    prints is everything the person cannot see - including the one notice that slot pushed out - and the
    lines on screen and that number add up to what the log published."""
    config = DeskConfig(path=tmp_path / "cfg.json")
    tab = LogTab(Library(tmp_path / "captures"), config, ScriptedWorker([_look(501, 0, 501)]))
    tab.set_instruments([("hantek", "dso2d15")])
    tab.drain()

    assert len(tab.notice_lines()) == MAX_VIEW_NOTICES, "the panel is not a full list"
    shown = _shown(tab)
    assert len(shown) == MAX_VIEW_NOTICES - 1        # one slot is the "more" line, not a notice
    printed = _printed_missed(tab)
    assert printed == 2, f"the panel says {printed} more; it is showing {len(shown)} of 501"
    assert len(shown) + printed == 501


def test_a_missed_count_mixing_queue_drops_and_its_own_evictions(qtbot, tmp_path):
    """Two looks: the worker's queue dropped some notices before they got here, and this list let go of
    older ones itself. The number printed is every notice not on screen, and the lines on screen plus that
    number are everything the log said."""
    config = DeskConfig(path=tmp_path / "cfg.json")
    # 400 notices arrive whole, then 300 more with 250 dropped on the way: 950 said in all.
    tab = LogTab(Library(tmp_path / "captures"), config,
                 ScriptedWorker([_look(400, 0, 400), _look(300, 250, 950)]))
    tab.set_instruments([("hantek", "dso2d15")])

    tab.drain()                                      # nothing missed yet: 400 lines, no summary
    assert _printed_missed(tab) is None
    assert len(_shown(tab)) == 400

    tab.drain()
    shown = _shown(tab)
    assert len(shown) == MAX_VIEW_NOTICES - 1        # the list is full and the summary line takes a slot
    printed = _printed_missed(tab)
    assert printed == 451, f"the panel says {printed} more; it shows {len(shown)} of 950"
    assert len(shown) + printed == 950               # 250 dropped + 200 evicted + 1 hidden by the line
    assert tab.notices_missed() == printed, "what the panel prints and what the view reports differ"


# ---- the window, a running log, and closing ------------------------------------------------------------


class StubLogWorker(QObject):
    """A log worker the window can close over: its Stop is answered when the test says so."""

    finished = Signal(str)
    pending = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []
        self._logging = False

    def start_log(self, definition, folder) -> None:
        self.calls.append("start_log")
        self._logging = True

    def stop_log(self) -> None:
        self.calls.append("stop_log")

    def is_logging(self) -> bool:
        return self._logging

    def snapshot(self):
        """Nothing to show: this stub never runs a log, it only answers Stop and close."""
        from metrideck.desk.log_worker import LogState

        return LogState(rows=0, row=None, notices=(), dropped=0, notice_events=0, elapsed_s=0.0,
                        finished=None)

    def take(self):
        """The one look at that nothing."""
        return self.snapshot()

    def shutdown(self, timeout_s: float = 10.0) -> bool:
        self.calls.append("shutdown")
        return True


@pytest.fixture
def window(qtbot, tmp_path):
    """The main window over stub workers, plus a `LogWorker` stub the test can drive."""
    from metrideck.desk.window import MainWindow
    from .test_fluke_panel import StubFlukeWorker
    from .test_window import StubWorker

    cfg = DeskConfig(path=tmp_path / "cfg.json")
    win = MainWindow(cfg, StubWorker(), make_fluke_worker=StubFlukeWorker)
    qtbot.addWidget(win)
    stub = StubLogWorker()
    win.log_worker = stub
    win.log_tab.use_worker(stub)
    return win, stub


def test_close_while_logging_asks_and_waits_for_finish(qtbot, tmp_path, monkeypatch, window):
    """Closing the window while a log runs asks once, stops the log, and stays open - hidden - until the
    log has finished: writer finalized, connections closed - before it closes."""
    asked = []

    def question(parent, title, text, buttons, default):
        asked.append((title, text))
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", question)
    quits: list[bool] = []
    monkeypatch.setattr(QApplication.instance(), "quit", lambda: quits.append(True))

    win, stub = window
    stub.start_log(definition(), tmp_path / "logs")
    win.show()
    win.close()

    assert len(asked) == 1 and "log is running" in asked[0][1]
    assert stub.calls == ["start_log", "stop_log"]
    assert not win.isVisible()                             # hidden, and still open: it waits for the log
    assert "shutdown" not in stub.calls

    stub._logging = False
    stub.finished.emit("stopped")
    qtbot.wait(1_500)                                      # the close retry timer's turn (a second)
    assert "shutdown" in stub.calls, "it closed the window before the log's thread was stopped"
    assert not win._close_timer.isActive()
    assert quits == [True], "the hidden window closed but the program would keep running"
    assert len(asked) == 1                                 # asked once: a retry is not a new request


def test_close_while_logging_keeps_running_when_answered_no(qtbot, tmp_path, monkeypatch, window):
    """"Keep running" is the default answer: the window stays open and the log keeps logging."""
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No)
    win, stub = window
    stub.start_log(definition(), tmp_path / "logs")
    win.show()
    win.close()
    assert win.isVisible()
    assert stub.calls == ["start_log"]


# ---- loading a preset: the desk logs what the file asked for -------------------------------------------

class IdleWorker(ScriptedWorker):
    """The scripted notice-view worker, saying no log is running: the tab keeps its fields and its Load
    preset… button for itself, which is what a test that loads a preset needs."""

    def is_logging(self) -> bool:
        return False


def preset_tab(tmp_path, instruments=(("hantek", "dso2d15"),)) -> LogTab:
    """A Log tab with nothing started and nothing ticked, on a temp config."""
    config = DeskConfig(path=tmp_path / "cfg.json")
    config.logs_dir = tmp_path / "logs"
    tab = LogTab(Library(tmp_path / "captures"), config, IdleWorker([]))
    tab.set_instruments(list(instruments))
    return tab


def load_preset(tab: LogTab, monkeypatch, preset: LogDefinition, tmp_path) -> list[str]:
    """Press Load preset… on a file written the way the CLI writes one; returns what the tab said."""
    path = tmp_path / "preset.json"
    preset.save_preset(path)
    said: list[str] = []
    tab.message.connect(said.append)
    monkeypatch.setattr(QFileDialog, "getOpenFileName",
                        staticmethod(lambda *args, **kwargs: (str(path), "Log preset (*.json)")))
    tab.load_preset_button.click()
    return said


def field_values(tab: LogTab) -> tuple:
    """What the tab's own cadence fields say right now."""
    return (tab.interval_spin.value(), tab.duration_spin.value(), tab.rows_spin.value(),
            tab.waveform_spin.value(), tab.stop_combo.currentIndex(), tab.name_edit.text())


def test_a_preset_the_desk_cannot_show_is_refused_not_squeezed(qtbot, monkeypatch, tmp_path):
    """A three-day log taking a row every two days is a valid preset - the CLI takes any duration and any
    interval from 0.2 s - and the desk used to load it as whatever its spin boxes could hold: the numbers
    were clamped on the way in and Start wrote a different log from the one the file asked for. The tab says
    what it cannot show, in the words of the field that cannot show it, and changes nothing at all."""
    tab = preset_tab(tmp_path)
    before = field_values(tab)
    preset = LogDefinition(name="Three days", readings=(ReadingRef("hantek", "ch1.freq"),),
                           interval_s=172_800.0, duration_s=7_776_000.0, max_rows=24)

    said = load_preset(tab, monkeypatch, preset, tmp_path)

    assert field_values(tab) == before, "the tab took a preset it cannot show and squeezed it"
    assert tab.selected_readings() == []
    text = "\n".join(said)
    assert "172800" in text and "7776000" in text, said
    assert "interval" in text and "duration" in text, said
    assert tab.name_edit.text() == "Bench log", "the tab was half-filled with a preset it refused"


def test_a_two_day_preset_loads_as_the_two_day_log_it_says_it_is(qtbot, monkeypatch, tmp_path):
    """The round trip the review asked for: a 48-hour preset at two-hour rows, with both stop limits and a
    waveform every 50 rows, comes back out of the desk's fields as the same definition. A log the CLI can be
    given is not something the desk may quietly shorten to a day."""
    tab = preset_tab(tmp_path)
    preset = LogDefinition(name="Two days", readings=(ReadingRef("hantek", "ch1.freq"),),
                           interval_s=7200.0, duration_s=172_800.0, max_rows=24, waveform_every=50)

    load_preset(tab, monkeypatch, preset, tmp_path)

    assert tab.definition() == preset
    assert tab.reading_checks["hantek:ch1.freq"].isChecked()


def test_a_preset_more_precise_than_the_field_shows_is_refused(qtbot, monkeypatch, tmp_path):
    """A row every third of a second is a valid preset and a field with two decimals is a field that shows
    0.33: rounding it in silence is another log than the one that was asked for."""
    tab = preset_tab(tmp_path)
    preset = LogDefinition(name="Thirds", readings=(ReadingRef("hantek", "ch1.freq"),),
                           interval_s=1 / 3, duration_s=60.0)

    said = load_preset(tab, monkeypatch, preset, tmp_path)

    assert tab.interval_spin.value() == 1.0, "the tab rounded an interval it cannot enter"
    text = "\n".join(said)
    assert "0.33333" in text or "0.333" in text, said
    assert str(log_tab_mod.INTERVAL_PLACES) in text, said


def test_a_preset_naming_an_instrument_that_is_not_there_is_refused(qtbot, monkeypatch, tmp_path):
    """A preset for a scope and a meter, loaded with only the scope connected: ticking the reading it could
    and saying nothing about the one it could not leaves Start writing a log with a column missing. Either
    the whole preset is what the desk can log, or none of it is loaded."""
    tab = preset_tab(tmp_path)
    preset = LogDefinition(name="Mixed", readings=(ReadingRef("hantek", "ch1.freq"),
                                                   ReadingRef("fluke123", "A.main")),
                           interval_s=1.0, duration_s=60.0)

    said = load_preset(tab, monkeypatch, preset, tmp_path)

    assert tab.selected_readings() == [], "Start could log the subset the preset did not ask for"
    text = "\n".join(said)
    assert "fluke123" in text and "A.main" in text, said


def test_a_preset_the_desk_can_show_still_loads_in_one_click(qtbot, monkeypatch, tmp_path):
    """Refusing what cannot be shown must not make the ordinary case harder: a preset within the fields, for
    instruments that are connected, loads as it always did."""
    tab = preset_tab(tmp_path)
    preset = LogDefinition(name="Ordinary", readings=(ReadingRef("hantek", "ch1.freq"),),
                           interval_s=0.5, duration_s=3600.0, max_rows=1000, waveform_every=100)

    said = load_preset(tab, monkeypatch, preset, tmp_path)

    assert tab.definition() == preset
    assert any("Ordinary" in line for line in said), said


def test_a_meter_first_preset_is_still_meter_first_when_it_starts(qtbot, monkeypatch, tmp_path):
    """The first instrument in a mixed log is the one its periodic waveforms come from, so the order a
    preset lists its readings in is not how the file happened to be written: it says which instrument the
    log captures. The picker is built in the order the instruments were found, and the desk used to take
    the columns from the picker - a meter-first preset came out of Start logging the scope's waveforms."""
    tab = preset_tab(tmp_path, instruments=(("hantek", "dso2d15"), ("fluke123", "fluke123")))
    preset = LogDefinition(name="Meter first", readings=(ReadingRef("fluke123", "A.main"),
                                                         ReadingRef("hantek", "ch1.freq")),
                           interval_s=1.0, duration_s=60.0, waveform_every=10)

    load_preset(tab, monkeypatch, preset, tmp_path)

    assert [str(ref) for ref in tab.selected_readings()] == ["fluke123:A.main", "hantek:ch1.freq"], \
        "Start took the columns in the picker's order, not the preset's"
    assert tab.definition() == preset

    out = tmp_path / "again.json"
    monkeypatch.setattr(QFileDialog, "getSaveFileName",
                        staticmethod(lambda *args, **kwargs: (str(out), "Log preset (*.json)")))
    tab.save_preset_button.click()
    assert LogDefinition.from_json(json.loads(out.read_bytes().decode("utf-8"))) == preset, \
        "Save preset wrote the picker's order back over the preset's"


def test_a_preset_order_survives_the_instruments_being_listed_again(qtbot, monkeypatch, tmp_path):
    """The desk re-lists the instruments while the person is sitting on the tab, and the new list can come
    back in another order. The log they loaded is the same log: what was ticked stays ticked, and it stays
    in the order the preset gave it, with a reading that only just appeared at the end."""
    tab = preset_tab(tmp_path, instruments=(("hantek", "dso2d15"), ("fluke123", "fluke123")))
    preset = LogDefinition(name="Meter first", readings=(ReadingRef("fluke123", "A.main"),
                                                         ReadingRef("hantek", "ch1.freq")),
                           interval_s=1.0, duration_s=60.0, waveform_every=10)
    load_preset(tab, monkeypatch, preset, tmp_path)

    tab.set_instruments([("fluke123", "fluke123"), ("hantek", "dso2d15")])

    assert [str(ref) for ref in tab.selected_readings()] == ["fluke123:A.main", "hantek:ch1.freq"]


def test_the_refusal_names_what_the_fields_actually_hold(qtbot, tmp_path):
    """The check and the spin boxes are two ways of saying the same limits, so they are made of the same
    numbers: a refusal that named a limit the field did not have would be as misleading as the clamp was."""
    tab = preset_tab(tmp_path)
    assert (tab.interval_spin.minimum(), tab.interval_spin.maximum()) == (
        log_tab_mod.MIN_INTERVAL_S, log_tab_mod.MAX_INTERVAL_S)
    assert tab.interval_spin.decimals() == log_tab_mod.INTERVAL_PLACES
    assert (tab.duration_spin.minimum(), tab.duration_spin.maximum()) == (
        log_tab_mod.MIN_DURATION_S, log_tab_mod.MAX_DURATION_S)
    assert tab.duration_spin.decimals() == log_tab_mod.DURATION_PLACES
    assert (tab.rows_spin.minimum(), tab.rows_spin.maximum()) == (1, log_tab_mod.MAX_ROWS)
    assert (tab.waveform_spin.minimum(), tab.waveform_spin.maximum()) == (0, log_tab_mod.MAX_WAVEFORM_ROWS)


def _picker_header(tab: LogTab, column: int) -> str:
    return tab._picker_layout.itemAtPosition(0, column).widget().text()


def test_log_tab_headers_and_labels(qtbot, tmp_path):
    """The model's name heads its column and the readings say what they are; the keys stay the readings' own
    names, so a preset or a CSV written from them does not change."""
    tab = preset_tab(tmp_path, instruments=(("fluke123", "fluke123"),))
    assert _picker_header(tab, 0) == "Fluke 123"
    assert tab.reading_checks["fluke123:A.main"].text() == "A Main"
    assert tab.reading_checks["fluke123:A.max_time"].text() == "A Maximum time"


def test_log_tab_two_same_models_keep_ids(qtbot, tmp_path):
    """Two instruments of one model are told apart by their ids in the headers, and nothing else changes."""
    tab = preset_tab(tmp_path, instruments=(("bench-a", "fluke123"), ("bench-b", "fluke123")))
    assert _picker_header(tab, 0) == "Fluke 123 (bench-a)"
    assert _picker_header(tab, 1) == "Fluke 123 (bench-b)"
    assert "bench-a:A.main" in tab.reading_checks and "bench-b:A.main" in tab.reading_checks
