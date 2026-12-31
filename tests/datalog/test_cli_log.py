"""`metrideck log`: the definition first, then the instruments, then one row at a time.

Everything runs in this process: the service is the in-process fake of `service/test_slots.py` (a
`FakeTransport` for the Hantek, a simulated Fluke 123 behind a real `SerialLink` for the meter), and the
instrument registry, the service folder and the desk config are the temp ones of `conftest.py`. No test
starts a service process, opens a real serial port, or writes outside its own temp folder."""
from __future__ import annotations

import json
import re
import sys
import threading
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from metrideck import cli
from metrideck.cli import main
from metrideck.datalog import sources as sources_module
from metrideck.records import library as library_mod
from metrideck.fake import FakeTransport
from metrideck.instruments.registry import add_instrument, load_instruments
from metrideck.scope import Scope
from metrideck.service import launch
from metrideck.service.server import ScopeService

from service.test_slots import Bench, MeterPort, no_link_pauses  # noqa: F401 - the autouse fixture


@pytest.fixture(autouse=True)
def no_service_process(tmp_path, monkeypatch):
    """The CLI finds the in-process service below; it must never start, stop or reach another one."""
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path / "svc"))

    def start_service(*args, **kwargs):
        raise AssertionError("a test tried to start a scope service process")

    monkeypatch.setattr(launch, "start_service", start_service)


@pytest.fixture
def configured():
    """The meter the readings can name: `fluke123` on COM6, in this test's own registry."""
    return add_instrument("fluke123", "COM6")


class MeterBench(Bench):
    """The bench of `test_slots.py`, with a simulated meter for whatever instrument is asked for."""

    def __init__(self) -> None:
        super().__init__()
        self.asked: list[str] = []              # every instrument whose link the service opened

    def port(self, ident) -> MeterPort:
        return self.ports.setdefault(ident, MeterPort())

    def open(self, config):
        self.asked.append(config.id)
        self.port(config.id)
        return super().open(config)


class FakeService:
    """An in-process MetriDeck service: the simulated scope and meters, its endpoint in the temp folder."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self.bench = MeterBench()
        self.hantek = FakeTransport()
        self.service = ScopeService(self._factory, idle_s=600, endpoint_dir=directory,
                                    instruments=load_instruments(), open_fluke_link=self.bench.open)
        self.ep = self.service.start()

    def _factory(self, resource, ms) -> FakeTransport:
        self.hantek.closed = False              # (re)opening USB hands out the same simulated scope
        return self.hantek

    def status(self) -> dict:
        return self.service.status_v2()

    def clients(self) -> list[dict]:
        """Who the service is talking to now: an instrument left open by the CLI still shows here."""
        return self.status()["clients"]

    def wait_no_clients(self, timeout: float = 2.0) -> None:
        """Wait briefly for the service thread to process closed client sockets, then assert none remain."""
        deadline = time.monotonic() + timeout
        while self.clients() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert self.clients() == []

    def stop(self) -> None:
        self.service.stop()


@pytest.fixture
def service(configured, tmp_path):
    svc = FakeService(tmp_path / "svc")
    yield svc
    svc.stop()


def run_log(*args, json_mode: bool = False):
    return CliRunner().invoke(main, ["--json", "log", *args] if json_mode else ["log", *args])


def _wait_until(pred, why: str, timeout: float = 10.0) -> None:
    """Poll something the service changes on its own thread, and say so when it never happens."""
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > deadline:
            raise AssertionError(why)
        time.sleep(0.01)


def log_files(folder: Path) -> tuple[Path, dict, list[dict]]:
    """The one log in `folder`: its CSV, its sidecar and its journal events."""
    csvs = list(folder.glob("*.csv"))
    assert len(csvs) == 1, list(folder.iterdir())
    sidecar = json.loads(csvs[0].with_suffix(".json").read_text(encoding="utf-8"))
    journal = csvs[0].with_suffix(".events.jsonl")
    events = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines() if line.strip()]
    return csvs[0], sidecar, events


# ---- a run through the service --------------------------------------------------------------------------------

def test_cli_log_rows_and_files(service, tmp_path):
    """Two instruments, three rows: the three log files, the header's units, and rows on stdout."""
    out = tmp_path / "logs"
    r = run_log("--read", "hantek:ch1.freq", "--read", "fluke123:A.main", "--every", "0.2",
                "--rows", "3", "--name", "Bench run", "--out", str(out))
    assert r.exit_code == 0, r.stderr

    csv_path, sidecar, _ = log_files(out)
    assert re.fullmatch(r"\d{4}-\d\d-\d\d_\d{6}_Bench run", csv_path.stem), csv_path.name
    assert csv_path.with_suffix(".json").exists() and csv_path.with_suffix(".events.jsonl").exists()

    lines = csv_path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "time,elapsed_s,hantek.ch1.freq [Hz],fluke123.A.main"
    assert len(lines) == 4                                    # header + three rows
    stamp = lines[1].split(",")[0]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}[+-]\d{2}:\d{2}", stamp), stamp

    assert sidecar["stop_reason"] == "rows" and sidecar["rows"] == 3
    assert sidecar["definition"]["interval_s"] == 0.2 and sidecar["definition"]["max_rows"] == 3
    assert sidecar["journal"] == f"{csv_path.stem}.events.jsonl"
    hantek, meter = sidecar["instruments"]["hantek"], sidecar["instruments"]["fluke123"]
    assert hantek["model"] == "dso2d15" and "DSO2D15" in hantek["identity"]
    assert meter["model"] == "fluke123" and meter["identity"]
    assert hantek["settings_at_start"]["CH1 scale"] and meter["settings_at_start"]

    rows = [line for line in r.stdout.splitlines() if line.strip()]
    assert len(rows) == 3, r.stdout
    assert "hantek.ch1.freq=" in rows[0] and "kHz" in rows[0] and "fluke123.A.main=" in rows[0]
    assert str(csv_path) in r.stderr and "rows" in r.stderr
    assert service.bench.asked == ["fluke123"]
    service.wait_no_clients()                                 # every connection closed by the end


def test_cli_log_fluke_only(service, tmp_path):
    """Readings from one meter only: the scope is never opened, not even to look at it."""
    out = tmp_path / "logs"
    results: list = []
    thread = threading.Thread(target=lambda: results.append(
        run_log("--read", "fluke123:A.main", "--every", "0.5", "--rows", "3", "--out", str(out))))
    thread.start()
    try:
        _wait_until(lambda: any(c["name"] == "metrideck log" for c in service.clients()),
                    "the log never connected")
        during = service.status()                   # what the service sees while the log is running
    finally:
        thread.join(30)
        assert not thread.is_alive()

    assert [c["instrument"] for c in during["clients"]] == ["fluke123"]
    assert during["instruments"]["hantek"]["usb"] == "closed"
    assert results and results[0].exit_code == 0, results[0].stderr if results else "the log never ran"
    assert service.hantek.log == []                 # not one SCPI query went to the scope, at all
    assert service.bench.asked == ["fluke123"]
    _, sidecar, _ = log_files(out)
    assert list(sidecar["instruments"]) == ["fluke123"]


# ---- the definition, before any hardware -----------------------------------------------------------------------

@pytest.mark.parametrize("text, seconds", [("2h", 7200.0), ("90m", 5400.0), ("30s", 30.0), ("45", 45.0),
                                           ("1.5h", 5400.0)])
def test_cli_log_duration_parse(tmp_path, text, seconds):
    """`--duration` is `2h`, `90m`, `30s` or plain seconds, and reaches the definition as seconds."""
    preset = tmp_path / "p.json"
    r = run_log("--read", "hantek:ch1.freq", "--duration", text, "--save-preset", str(preset))
    assert r.exit_code == 0, r.stderr
    assert json.loads(preset.read_text(encoding="utf-8"))["duration_s"] == seconds


@pytest.mark.parametrize("text", ["2d", "h2", "90x", "-5s", "2 hours", "0"])
def test_cli_log_duration_refused(tmp_path, text):
    preset = tmp_path / "p.json"
    r = run_log("--read", "hantek:ch1.freq", "--duration", text, "--save-preset", str(preset))
    assert r.exit_code == 2
    assert "duration" in r.stderr
    assert not preset.exists()


@pytest.mark.parametrize("ref, why", [("hantek:not_a_reading", "not_a_reading"),
                                      ("fluke123:A.nope", "A.nope"),
                                      ("nosuch:A.main", "nosuch")])
def test_cli_log_invalid_definition_before_hardware(service, tmp_path, ref, why):
    """A reading that cannot be logged is refused while the files and the instruments still sit untouched."""
    out = tmp_path / "logs"
    r = run_log("--read", ref, "--every", "0.2", "--rows", "1", "--out", str(out))
    assert r.exit_code == 2
    assert why in r.stderr
    assert not out.exists()
    assert service.bench.asked == [] and service.hantek.log == []
    service.wait_no_clients()


def test_cli_log_save_preset_without_device(service, tmp_path):
    """`--save-preset` writes the definition and leaves: no instrument is opened, and it exits 0."""
    preset = tmp_path / "p.json"
    r = run_log("--read", "hantek:ch1.vpp", "--read", "fluke123:A.main", "--every", "5",
                "--duration", "90m", "--rows", "100", "--waveform-every", "10", "--name", "Night",
                "--save-preset", str(preset))
    assert r.exit_code == 0, r.stderr
    data = json.loads(preset.read_text(encoding="utf-8"))
    assert data == {"format": 1, "name": "Night", "readings": ["hantek:ch1.vpp", "fluke123:A.main"],
                    "interval_s": 5.0, "duration_s": 5400.0, "max_rows": 100, "waveform_every": 10}
    assert service.bench.asked == [] and service.hantek.log == []
    service.wait_no_clients()
    assert not list(tmp_path.rglob("*.csv"))


def test_cli_log_preset_then_overrides(service, tmp_path):
    """The preset first, then the command line: `--rows` shortens it, and a preset with no `--read` logs."""
    preset = tmp_path / "p.json"
    made = run_log("--read", "hantek:ch1.freq", "--every", "2", "--rows", "50", "--name", "From preset",
                   "--save-preset", str(preset))
    assert made.exit_code == 0, made.stderr

    out = tmp_path / "logs"
    r = run_log("--preset", str(preset), "--every", "0.2", "--rows", "2", "--out", str(out))
    assert r.exit_code == 0, r.stderr
    csv_path, sidecar, _ = log_files(out)
    assert csv_path.stem.endswith("_From preset"), csv_path.name
    assert sidecar["definition"]["interval_s"] == 0.2 and sidecar["definition"]["max_rows"] == 2
    assert sidecar["definition"]["readings"] == ["hantek:ch1.freq"]


# ---- ending, and the instruments afterwards ---------------------------------------------------------------------

def test_cli_log_ctrl_c_exit_0(service, tmp_path, monkeypatch):
    """Ctrl-C in a reading: the log is closed and rolled back, every connection is let go, exit 0."""
    calls: list[int] = []

    def interrupted_read(self, readings):
        calls.append(len(readings))
        if len(calls) >= 2:
            raise KeyboardInterrupt
        return {name: (1.0, None) for name in readings}

    monkeypatch.setattr(sources_module.HantekSource, "read", interrupted_read)
    out = tmp_path / "logs"
    r = run_log("--read", "hantek:ch1.freq", "--read", "fluke123:A.main", "--every", "0.2", "--rows", "9",
                "--out", str(out))
    assert r.exit_code == 0, r.stderr
    assert len(calls) == 2

    csv_path, sidecar, _ = log_files(out)
    assert sidecar["stop_reason"] == "interrupted" and sidecar["rows"] == 1
    assert len(csv_path.read_text(encoding="utf-8").splitlines()) == 2   # the interrupted row left nothing
    assert "interrupted" in r.stderr
    service.wait_no_clients()                                 # the meter and the scope were both closed


def test_cli_log_does_not_block_other_clients(service, tmp_path, monkeypatch):
    """A log holds each instrument for one row and gives it back: while it is still running, another
    client connects and measures together inside one interval. Readiness comes from the runner's
    post-commit `on_row`: what the CSV happens to hold says nothing about the writer's commit point,
    and a row that is visible can still be rolled back. Because the run asks for 999 rows it can only
    end when this test says so, and it says so whatever happens in between - a worker left alive behind a
    failed assertion would keep a client on the fake service and outlive the fixtures that made it."""
    out = tmp_path / "logs"
    interval_s = 2.0
    results: list = []
    first_row = threading.Event()
    cancel = threading.Event()      # asked for before the worker starts: a runner built late still stops
    runners: list = []
    real_runner = cli.LogRunner

    class SignallingRunner(real_runner):
        """The runner with a bell on the callback that reports a row the writer has already committed, and
        an eye on `cancel`: the test can give up while the CLI is still opening its instruments, at which
        point no runner exists to stop yet, so the one that arrives later has to stop itself."""

        def __init__(self, *args, on_row=None, **kwargs):
            def reported(row: dict) -> None:
                if on_row is not None:
                    on_row(row)
                first_row.set()

            super().__init__(*args, on_row=reported, **kwargs)
            runners.append(self)
            if cancel.is_set():
                self.stop()

    monkeypatch.setattr(cli, "LogRunner", SignallingRunner)
    worker = threading.Thread(name="cli-log-worker", target=lambda: results.append(
        run_log("--read", "hantek:ch1.freq", "--every", str(interval_s), "--rows", "999", "--out", str(out))),
        daemon=True)                # a backstop for the interpreter, never a substitute for joining below
    worker.start()
    try:
        assert first_row.wait(15), "the log never committed a row"
        started = time.monotonic()
        # `wait_s` bounds the second client's wait: a log that hogged the scope fails this test, not hangs it
        with Scope.open(kind="client", share=True, name="other", wait_s=10) as other:
            value = other.measure(1, "freq", invalid="none")["freq"]
        took = time.monotonic() - started                   # connecting and measuring, together
        assert worker.is_alive(), "the log had ended before the measurement finished"
    finally:
        # However this test ends, the 999-row run it started ends with it: cancel, stop what registered,
        # join. `stop()` cannot cut into a call already in flight, so a worker still standing after the
        # join loses the service under it, which is what its own client is waiting on.
        cancel.set()
        for runner in runners:                              # the log runs until this test says otherwise
            runner.stop()
        worker.join(30)
        if worker.is_alive():
            service.stop()                                  # idempotent: the fixture's teardown can repeat it
            worker.join(30)
        assert not worker.is_alive(), "the logging worker outlived the test"

    assert value == pytest.approx(1000, rel=0.01)
    assert took < interval_s, f"connecting and measuring took {took:.2f} s, a whole interval"
    assert results and results[0].exit_code == 0, results[0].stderr if results else "the log never ran"
    _, sidecar, _ = log_files(out)
    assert sidecar["stop_reason"] == "stopped" and sidecar["rows"] >= 1


@pytest.mark.parametrize("failure, code", [(RuntimeError("the runner could not be built"), 2),
                                           (KeyboardInterrupt(), 130)])
def test_cli_log_a_failure_before_the_run_still_closes_the_log(service, tmp_path, monkeypatch, failure, code):
    """Whatever goes wrong between opening the log and handing it to the runner, the log is finalized
    and the instruments let go: the writer has an owner from the moment it exists."""
    def broken_runner(*args, **kwargs):
        raise failure

    monkeypatch.setattr(cli, "LogRunner", broken_runner)
    out = tmp_path / "logs"
    r = run_log("--read", "fluke123:A.main", "--every", "0.2", "--rows", "1", "--out", str(out))
    assert r.exit_code == code, r.stderr

    csv_path, sidecar, _ = log_files(out)
    assert sidecar["stop_reason"] == "failed to start" and sidecar["rows"] == 0
    assert len(csv_path.read_text(encoding="utf-8").splitlines()) == 1      # the header, and no row
    service.wait_no_clients()


def test_cli_log_a_service_that_goes_away_mid_run_is_a_failed_log(service, tmp_path):
    """Ruling L11 through the command line: the service dies under a running log, and the command ends
    saying which instrument it lost, with the error exit code every other failure of the command has. It
    does not run on blanking that instrument to its row limit and call the result a finished log."""
    out = tmp_path / "logs"
    results: list = []
    thread = threading.Thread(target=lambda: results.append(
        run_log("--read", "hantek:ch1.freq", "--every", "0.2", "--duration", "10", "--out", str(out))),
        daemon=True)                # a backstop for the interpreter; --duration bounds the log itself
    thread.start()
    try:
        _wait_until(lambda: any(len(p.read_text(encoding="utf-8").splitlines()) >= 2 for p in out.glob("*.csv")),
                    "the log never wrote a row")
        service.stop()                          # the service goes away under the running log
        thread.join(20)
    finally:
        service.stop()                          # idempotent: the fixture's teardown can repeat it
    assert not thread.is_alive(), "the log was still running 20 s after its service went away"
    assert results and results[0].exit_code == 2, results[0].stderr if results else "the log never ran"
    assert "failed: lost connection to hantek" in results[0].stderr, results[0].stderr

    _, sidecar, events = log_files(out)
    assert sidecar["stop_reason"] == "failed: lost connection to hantek" and sidecar["rows"] >= 1
    assert [e["instrument"] for e in events if e["kind"] == "error" and e["row"] is None] == ["hantek"]


def test_cli_log_fake_needs_no_service(configured, tmp_path):
    """`--fake` logs from the simulated instruments of its own: no service, no port, no hardware."""
    out = tmp_path / "logs"
    r = CliRunner().invoke(main, ["--fake", "log", "--read", "hantek:ch1.freq", "--read", "fluke123:A.main",
                                  "--every", "0.2", "--rows", "2", "--out", str(out)])
    assert r.exit_code == 0, r.stderr
    _, sidecar, _ = log_files(out)
    assert sidecar["rows"] == 2
    assert set(sidecar["instruments"]) == {"hantek", "fluke123"}
    assert sidecar["instruments"]["hantek"]["identity"] and sidecar["instruments"]["fluke123"]["identity"]


# ---- what the global options may say about a log ---------------------------------------------------------------

def test_the_hardware_guard_is_in_place():
    """The `conftest.py` guard is live for this test too, so nothing here can reach the bench - not a
    red test, and not a re-added direct path. It checks the openers rather than calling them: were it to
    call them and the guard had gone, it would be the thing that reached the hardware. `pyvisa` is a
    dependency of the package; `serial` is the optional `fluke` extra, so that half waits for it."""
    import pyvisa

    assert getattr(pyvisa.ResourceManager, "refuses_hardware", "") == "pyvisa: a USB/VISA scan or open"

    serial = pytest.importorskip("serial")
    assert getattr(serial.Serial, "refuses_hardware", "") == "pyserial: a COM port"


def test_cli_log_ignores_an_unknown_instrument_option(tmp_path):
    """An `-i` the log does not use cannot veto it: a preset saves even if the name means nothing."""
    preset = tmp_path / "p.json"
    r = CliRunner().invoke(main, ["-i", "nosuch", "log", "--read", "hantek:ch1.freq",
                                  "--save-preset", str(preset)])
    assert r.exit_code == 0, r.stderr
    assert json.loads(preset.read_text(encoding="utf-8"))["readings"] == ["hantek:ch1.freq"]


def test_cli_log_runs_with_an_unrelated_instrument_option(service, tmp_path):
    """Same while logging: the log's instruments come from its readings, so an unknown `-i` is ignored."""
    out = tmp_path / "logs"
    r = CliRunner().invoke(main, ["-i", "nosuch", "log", "--read", "hantek:ch1.freq",
                                  "--every", "0.2", "--rows", "2", "--out", str(out)])
    assert r.exit_code == 0, r.stderr
    _, sidecar, _ = log_files(out)
    assert sidecar["rows"] == 2
    assert service.bench.asked == []
    service.wait_no_clients()


@pytest.fixture
def refused_opens(monkeypatch):
    """The CLI's own open entry points, recorded and refused. The service's own assertions cannot see a
    direct connection - it goes around the service - so the call itself is what this watches for."""
    calls: list[str] = []

    def refuse(what: str):
        def opener(*args, **kwargs):
            calls.append(what)
            raise AssertionError(f"the CLI tried to open {what}")
        return classmethod(opener)

    monkeypatch.setattr(cli.Scope, "open", refuse("the scope"))
    monkeypatch.setattr(cli.Fluke123, "connect", refuse("a meter"))
    return calls


@pytest.mark.parametrize("ref", ["hantek:ch1.freq", "fluke123:A.main"])
def test_cli_log_direct_is_refused(service, tmp_path, refused_opens, ref):
    """Ruling L9: a log always goes through the shared service, so `--direct` is refused before anything
    is opened - no instrument asked for, no connection, no instrument traffic, no log files. The
    `conftest.py` guard is the backstop: neither pyvisa nor pyserial may be reached either."""
    out = tmp_path / "logs"
    r = CliRunner().invoke(main, ["--direct", "log", "--read", ref, "--every", "0.2", "--rows", "1",
                                  "--out", str(out)])
    assert r.exit_code == 2, r.stdout + r.stderr
    assert refused_opens == [], f"the log asked for {refused_opens}"      # the sharpest witness: no open
    assert "direct" in r.stderr
    assert not out.exists()
    assert service.bench.asked == [] and service.hantek.log == []
    service.wait_no_clients()


def test_a_cli_log_that_cannot_reach_the_service_never_opens_usb(configured, tmp_path, monkeypatch):
    """The other half of ruling L9: a log is a shared client, so it holds the scope for one row at a time and
    gives it back. A service it cannot reach is therefore the run's ending, in words - never a scope taken
    directly on USB, which is where that sharing stops working and another program's session is cut."""
    from metrideck.errors import DsoError
    from metrideck.transport import VisaTransport

    def ensure(*args, **kwargs):
        raise DsoError("the scope service would not start")

    opened: list[str] = []
    monkeypatch.setattr(launch, "ensure_service", ensure)
    monkeypatch.setattr(VisaTransport, "open",
                        classmethod(lambda cls, *a, **k: opened.append(str(a))))

    out = tmp_path / "logs"
    r = run_log("--read", "hantek:ch1.freq", "--every", "0.2", "--rows", "1", "--out", str(out))
    assert r.exit_code == 2, r.stdout + r.stderr
    assert "would not start" in r.stderr, r.stderr
    assert opened == [], "the CLI log opened the scope on USB instead of refusing"
    assert not out.exists(), list(out.iterdir()) if out.exists() else out


# ---- what reaches stdout --------------------------------------------------------------------------------------

def test_cli_log_json_stdout_only_json(service, tmp_path):
    """With `--json` stdout is one JSON object per row and nothing else."""
    out = tmp_path / "logs"
    r = run_log("--read", "hantek:ch1.freq", "--read", "fluke123:A.main", "--every", "0.2", "--rows", "2",
                "--out", str(out), json_mode=True)
    assert r.exit_code == 0, r.stderr

    lines = [line for line in r.stdout.splitlines() if line.strip()]
    assert len(lines) == 2, r.stdout
    rows = [json.loads(line) for line in lines]
    assert [row["row"] for row in rows] == [0, 1]
    assert rows[0]["values"]["hantek.ch1.freq"] == pytest.approx(1000, rel=0.01)
    assert "fluke123.A.main" in rows[0]["values"]
    assert rows[0]["time"] and rows[1]["elapsed_s"] > rows[0]["elapsed_s"]
    assert str(out) in r.stderr                               # the path is not part of the JSON stream


def test_cli_log_json_rows_always_carry_events(service, tmp_path):
    """A row object always has `events`, empty when the row published none: one shape, always parseable."""
    out = tmp_path / "logs"
    r = run_log("--read", "hantek:ch1.freq", "--every", "0.2", "--rows", "2", "--out", str(out),
                json_mode=True)
    assert r.exit_code == 0, r.stderr

    rows = [json.loads(line) for line in r.stdout.splitlines() if line.strip()]
    assert len(rows) == 2, r.stdout
    assert all(isinstance(row["events"], list) for row in rows), r.stdout
    # nothing happened, but for a row that started late, which a busy computer adds
    assert [event for row in rows for event in row["events"] if event["kind"] != "delay"] == []


def test_cli_log_json_preset_leaves_stdout_empty(service, tmp_path):
    """stdout is for rows only: a preset-only call writes its file and acknowledges on stderr."""
    preset = tmp_path / "p.json"
    r = run_log("--read", "hantek:ch1.freq", "--save-preset", str(preset), json_mode=True)
    assert r.exit_code == 0, r.stderr
    assert r.stdout == "", r.stdout
    assert json.loads(preset.read_text(encoding="utf-8"))["readings"] == ["hantek:ch1.freq"]
    assert "preset" in r.stderr                               # the acknowledgement is still there


def test_cli_log_default_folder_follows_config(service, tmp_path, monkeypatch):
    """No `--out`: the log goes to the desk config's log folder, so the Library lists it."""
    logs = tmp_path / "chosen logs"
    config = tmp_path / "metrideck.json"
    config.write_text(json.dumps({"logs_dir": str(logs)}), encoding="utf-8")
    monkeypatch.setenv("METRIDECK_DESK_CONFIG", str(config))

    r = run_log("--read", "fluke123:A.main", "--every", "0.2", "--rows", "1")
    assert r.exit_code == 0, r.stderr
    assert logs.is_dir()
    _, sidecar, _ = log_files(logs)
    assert sidecar["rows"] == 1


def test_cli_log_waveforms_join_the_library(service, tmp_path, monkeypatch):
    """`--waveform-every` saves each waveform into the Library's captures folder, grouped by the log."""
    logs, captures = tmp_path / "logs", tmp_path / "captures"
    config = tmp_path / "metrideck.json"
    config.write_text(json.dumps({"logs_dir": str(logs), "captures_dir": str(captures)}), encoding="utf-8")
    monkeypatch.setenv("METRIDECK_DESK_CONFIG", str(config))

    r = run_log("--read", "hantek:ch1.freq", "--every", "0.2", "--rows", "3", "--waveform-every", "2",
                "--name", "With waves", "--out", str(logs))
    assert r.exit_code == 0, r.stderr

    npzs = sorted(captures.glob("*.npz"))
    assert len(npzs) == 1, npzs                              # after the 2nd of three rows
    assert "With waves row 1 hantek" in npzs[0].name, npzs[0].name
    meta = json.loads(npzs[0].with_suffix(".json").read_text(encoding="utf-8"))
    csv_path, sidecar, events = log_files(logs)
    assert meta["client"] == "metrideck log"
    assert meta["group"]["id"] == csv_path.stem
    assert meta["group"]["instruments"] == ["hantek"]
    assert meta["group"]["log"] == str(csv_path)      # where this log really is, not where logs usually go
    assert meta["settings"]["CH1 scale"]
    assert sidecar["counts"]["waveforms"] == 1
    saved = [e for e in events if e["kind"] == "waveform"]
    assert [e["npz"] for e in saved] == [npzs[0].name]


def test_a_waveform_of_a_log_written_elsewhere_says_where_that_log_is(service, tmp_path, monkeypatch):
    r"""`--out D:\logs` is the log's folder; the captures folder is still where the Library keeps captures.
    A row in the Library says which log a waveform came from, so it has to carry that log's own path: two
    runs that started in the same second, one from the CLI to its own folder and one from the desk to the
    configured one, share a stem and are not the same log."""
    elsewhere, captures = tmp_path / "cli-logs", tmp_path / "captures"
    config = tmp_path / "metrideck.json"
    config.write_text(json.dumps({"logs_dir": str(tmp_path / "usual-logs"),
                                  "captures_dir": str(captures)}), encoding="utf-8")
    monkeypatch.setenv("METRIDECK_DESK_CONFIG", str(config))

    r = run_log("--read", "hantek:ch1.freq", "--every", "0.2", "--rows", "3", "--waveform-every", "2",
                "--name", "Elsewhere", "--out", str(elsewhere))
    assert r.exit_code == 0, r.stderr

    npzs = sorted(captures.glob("*.npz"))
    assert len(npzs) == 1, npzs
    assert not (tmp_path / "usual-logs").exists()          # nothing went to the configured folder
    csvs = sorted(elsewhere.glob("*.csv"))
    assert len(csvs) == 1, csvs
    meta = json.loads(npzs[0].with_suffix(".json").read_text(encoding="utf-8"))
    assert meta["group"]["id"] == csvs[0].stem
    assert Path(meta["group"]["log"]).parent == elsewhere
    assert Path(meta["group"]["log"]).name == csvs[0].name


def test_a_relative_out_path_names_the_log_it_was_written_as(service, tmp_path, monkeypatch):
    """`--out run-output` is a folder under wherever the command happened to be run from, and the path saved
    with the waveforms has to say which run wrote them: two logs of the same name, from two folders, share a
    stem without being one log. The saved path is absolute - taken while the program still knew the directory
    its folder name was relative to, which is the only moment that does."""
    captures = tmp_path / "captures"
    config = tmp_path / "metrideck.json"
    config.write_text(json.dumps({"logs_dir": str(tmp_path / "usual-logs"),
                                  "captures_dir": str(captures)}), encoding="utf-8")
    monkeypatch.setenv("METRIDECK_DESK_CONFIG", str(config))

    desks = []
    for name in ("one", "two"):
        desk = tmp_path / name
        desk.mkdir()
        monkeypatch.chdir(desk)                          # the working directory the relative name means
        r = run_log("--read", "hantek:ch1.freq", "--every", "0.2", "--rows", "2", "--waveform-every", "2",
                    "--name", "Relative", "--out", "run-output")
        assert r.exit_code == 0, r.stderr
        desks.append(desk)

    csvs = [sorted((desk / "run-output").glob("*.csv")) for desk in desks]
    assert [len(found) for found in csvs] == [1, 1], csvs
    npzs = sorted(captures.glob("*.npz"))
    assert len(npzs) == 2, npzs
    saved = {json.loads(npz.with_suffix(".json").read_text(encoding="utf-8"))["group"]["log"]
             for npz in npzs}
    assert saved == {str(found[0]) for found in csvs}, saved


@pytest.mark.skipif(sys.platform != "win32", reason="a drive-relative path is a Windows spelling")
def test_a_drive_relative_out_path_is_stored_fully_qualified(service, tmp_path, monkeypatch):
    """`--out C:run-output` - a drive letter with no root - is Windows for "run-output in the current folder
    of drive C". It is not absolute, and joining it onto the working directory of some *other* drive leaves it
    exactly as it was: the log still lands where Windows means, but the path saved beside the waveforms names
    no folder to anything reading it later, and two such logs are one log again. The drive here is the one
    this test is already on, so nothing is written outside its temp folder."""
    captures = tmp_path / "captures"
    config = tmp_path / "metrideck.json"
    config.write_text(json.dumps({"logs_dir": str(tmp_path / "usual-logs"),
                                  "captures_dir": str(captures)}), encoding="utf-8")
    monkeypatch.setenv("METRIDECK_DESK_CONFIG", str(config))

    desk = tmp_path / "one"
    desk.mkdir()
    monkeypatch.chdir(desk)                          # the working directory the drive letter's own means
    drive = Path.cwd().drive                         # "C:", colon included - the drive this process is on
    r = run_log("--read", "hantek:ch1.freq", "--every", "0.2", "--rows", "2", "--waveform-every", "2",
                "--name", "Drive face", "--out", f"{drive}run-output")
    assert r.exit_code == 0, r.stderr

    found = sorted((desk / "run-output").glob("*.csv"))
    assert len(found) == 1, found                    # the folder Windows means, under this drive's directory
    npzs = sorted(captures.glob("*.npz"))
    assert len(npzs) == 1, npzs
    saved = json.loads(npzs[0].with_suffix(".json").read_text(encoding="utf-8"))["group"]["log"]
    assert Path(saved).is_absolute(), f"the log was saved as {saved!r}, which names no folder"
    assert saved == str(found[0]), saved


def test_a_waveform_that_lost_its_metadata_is_said_out_loud(service, tmp_path, monkeypatch):
    """`--waveform-every` with the Library's metadata write failing and its folder otherwise writable: the
    NPZ is kept (it is the part worth recovering), and the log has to say what is missing rather than note an
    ordinary waveform. The warning is in the journal beside the waveform, in the sidecar's `recent` tail, and
    on stderr where the person watching the log can see it."""
    logs, captures = tmp_path / "logs", tmp_path / "captures"
    config = tmp_path / "metrideck.json"
    config.write_text(json.dumps({"logs_dir": str(logs), "captures_dir": str(captures)}), encoding="utf-8")
    monkeypatch.setenv("METRIDECK_DESK_CONFIG", str(config))
    monkeypatch.setattr(library_mod, "_write_sidecar",
                        lambda _rec: (_ for _ in ()).throw(OSError(13, "denied")))

    r = run_log("--read", "hantek:ch1.freq", "--every", "0.2", "--rows", "3", "--waveform-every", "2",
                "--name", "Half saved", "--out", str(logs))
    assert r.exit_code == 0, r.stderr

    npzs = sorted(captures.glob("*.npz"))
    assert len(npzs) == 1, npzs                                 # the capture itself is kept
    assert not npzs[0].with_suffix(".json").exists()            # its metadata is what failed
    _, sidecar, events = log_files(logs)
    assert [e["kind"] for e in events if e["kind"] in ("waveform", "warning")] == ["waveform", "warning"]
    warning = [e for e in events if e["kind"] == "warning"][0]
    assert warning["npz"] == npzs[0].name and warning["row"] == 1
    assert "sidecar" in warning["reason"], warning
    assert sidecar["recent"]["warning"][0]["npz"] == npzs[0].name
    assert "warning row 1 hantek: metadata sidecar was not saved" in r.stderr, r.stderr


def test_log_is_not_a_scope_command(service, tmp_path):
    """`log` reads its instruments from its readings, so the global `-i` is not what it opens."""
    out = tmp_path / "logs"
    r = CliRunner().invoke(main, ["-i", "fluke123", "log", "--read", "fluke123:A.main",
                                  "--every", "0.2", "--rows", "1", "--out", str(out)])
    assert r.exit_code == 0, r.stderr
    assert service.bench.asked == ["fluke123"]
    assert service.hantek.log == []


def test_log_help_lists_the_options():
    """The command documents itself: what to read, how often, when to stop, and presets."""
    r = CliRunner().invoke(main, ["log", "--help"])
    assert r.exit_code == 0, r.stderr
    for flag in ("--read", "--every", "--duration", "--rows", "--waveform-every", "--name", "--out",
                 "--preset", "--save-preset"):
        assert flag in r.output, flag
    assert "log" in cli.main.commands
