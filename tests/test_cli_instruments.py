"""`metrideck -i`, `status`, `instruments`, and the `fluke` group through the service.

The service, where one is needed, runs in this process: the Hantek is a FakeTransport and each meter is a
simulated Fluke 123 behind a real `SerialLink` (the bench of service/test_slots.py). Every test has its own
registry and service folder, and none may start a service process."""
from __future__ import annotations

import functools
import json

import numpy as np
import pytest
from click.testing import CliRunner

from metrideck import cli
from metrideck.cli import main
from metrideck.errors import DsoError
from metrideck.fake import FakeTransport
from metrideck.instruments import registry
from metrideck.instruments.fluke import Fluke123, sim123
from metrideck.instruments.fluke import link as link_module
from metrideck.instruments.registry import add_instrument, load_instruments, remove_instrument
from metrideck.service import launch, server
from metrideck.service.server import ScopeService
from metrideck.waveform import Capture

from service.conftest import raw_client, wait_until
from service.test_fluke_client import StubService
from service.test_slots import Bench, Bg, MeterPort

NOT_RUNNING = "MetriDeck service not running"
OLD_NOTICE = "The running service is older: restart it to see other instruments."
SAVED_NOTICE = "Saved; the running service will use it after a restart."
NO_FLUKE = "no Fluke configured: metrideck instruments add fluke123 COMx"
POWER_ON = "switching on needs --direct --port COMx (the service cannot reach a meter that is off)"
B_OFF = "B not captured: channel B is off"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """No test sees the user's registry or service, or starts one."""
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path / "svc"))
    for name in ("METRIDECK_SERVICE_EXTRA_ARGS", "METRIDECK_FLUKE_PORT", "METRIDECK_FLUKE_FAKE_MODE"):
        monkeypatch.delenv(name, raising=False)

    def start_service(*args, **kwargs):
        raise AssertionError("a test tried to start a service")

    monkeypatch.setattr(launch, "start_service", start_service)


@pytest.fixture(autouse=True)
def no_link_pauses(monkeypatch):
    """The pauses a real meter needs; the simulated one needs none."""
    for name in ("_PAUSE_S", "_CHAR_GAP_S", "_SETTLE_S", "_STATUS_PAUSE_S"):
        monkeypatch.setattr(link_module, name, 0.0)
    monkeypatch.setattr(link_module, "_RETRY_PAUSES_S", (0.0, 0.0, 0.0))


class AnyBench(Bench):
    """The bench of test_slots.py, with a meter for whatever instrument the registry comes to name."""

    def __init__(self):
        super().__init__()
        self.asked: list[str] = []

    def port(self, ident) -> MeterPort:
        return self.ports.setdefault(ident, MeterPort())

    def open(self, config):
        self.asked.append(config.id)
        self.port(config.id)
        return super().open(config)


class Service:
    def __init__(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        self.bench = AnyBench()
        self.reloads = 0
        load = functools.partial(load_instruments, strict=True)

        def load_registry():
            self.reloads += 1
            return load()

        self.service = ScopeService(lambda resource, ms: FakeTransport(), idle_s=60, endpoint_dir=directory,
                                    instruments=load_instruments(), open_fluke_link=self.bench.open,
                                    load_registry=load_registry)
        self.ep = self.service.start()
        self.sockets = []

    def port(self, ident="fluke123") -> MeterPort:
        return self.bench.port(ident)

    def meters(self) -> dict:
        return {ident: entry for ident, entry in self.service.status_v2()["instruments"].items()
                if ident != "hantek"}

    def hold(self, instrument="fluke123", name="bench script"):
        sock = raw_client(self.ep, name=name, protocol=2, instrument=instrument)
        self.sockets.append(sock)
        return sock

    def stop(self):
        for port in self.bench.ports.values():          # never leave a gate shut under stop()
            port.gated = None
            port.gate.set()
        for sock in self.sockets:
            sock.close()
        self.service.stop()


@pytest.fixture
def configured():
    """One configured meter, `fluke123` on COM6."""
    return add_instrument("fluke123", "COM6")


@pytest.fixture
def make_service(tmp_path):
    made = []

    def make() -> Service:
        made.append(Service(tmp_path / "svc"))
        return made[-1]

    yield make
    for service in made:
        service.stop()


@pytest.fixture
def service(configured, make_service):
    return make_service()


@pytest.fixture
def old_service(tmp_path):
    (tmp_path / "svc").mkdir(parents=True, exist_ok=True)
    stub = StubService(tmp_path / "svc")
    yield stub
    stub.close()


@pytest.fixture
def rejects(monkeypatch):
    """`rejects({"QW 21": 2})`: every simulated meter refuses those commands with those acknowledges."""
    wanted: dict[str, int] = {}
    execute = sim123.FakeFluke123Port._execute

    def refusing(self, name, argument):
        line = f"{name} {argument}".strip()
        if line in wanted:
            raise sim123._Rejected(wanted[line], 0)
        return execute(self, name, argument)

    monkeypatch.setattr(sim123.FakeFluke123Port, "_execute", refusing)
    return wanted.update


@pytest.fixture
def direct_opens(monkeypatch):
    """Records each direct open of a serial port, and opens nothing."""
    opened = []

    def open_meter(port, **kwargs):
        opened.append(port)
        raise ValueError("opened directly")

    monkeypatch.setattr(Fluke123, "open", open_meter)
    return opened


def run(*args):
    return CliRunner().invoke(main, list(args))


def ok(*args):
    result = run(*args)
    assert result.exit_code == 0, result.output
    return result


def out_json(*args):
    return json.loads(ok("--json", *args).stdout)


# ---- the Hantek is as it was --------------------------------------------------------------------------

def test_hantek_commands_unchanged_without_i(tmp_path):
    (tmp_path / "instruments.json").write_text("not json", encoding="utf-8")     # never even read
    for args in (["--fake"], ["--fake", "-i", "hantek"]):
        result = ok(*args, "--json", "measure", "ch1", "freq")
        assert json.loads(result.stdout)["freq"] == pytest.approx(1000, rel=0.01)
        assert result.stderr == ""
    assert "CH1 freq" in ok("--fake", "measure", "1", "freq").stdout
    assert "DSO2D15" in ok("--fake", "info").stdout
    assert "captured CH1" in ok("--fake", "capture").stdout


@pytest.mark.parametrize("channel", ["A", "b", "ch3"])
def test_hantek_channel_still_rejects_a(channel):
    result = run("--fake", "measure", channel, "freq")
    assert result.exit_code == 2
    assert f"channel must be ch1 or ch2, got {channel!r}" in result.stderr


def test_unknown_instrument_name_lists_the_configured_ones(configured):
    result = run("-i", "fluke9", "measure", "A", "main")
    assert result.exit_code == 2
    assert "no instrument named 'fluke9' (configured: hantek, fluke123)" in result.stderr


# ---- -i with a Fluke: capture -------------------------------------------------------------------------

def test_i_fluke_capture_npz(service, tmp_path):
    npz, table = tmp_path / "trace", tmp_path / "trace.csv"
    result = ok("-i", "fluke123", "capture", "--npz", str(npz), "--csv", str(table))
    captured = Capture.load(f"{npz}.npz")
    assert sorted(captured.traces) == [1, 2]
    assert f"saved {npz}.npz" in result.stdout and f"saved {table}" in result.stdout
    assert table.read_text(encoding="utf-8").startswith("A time_s,A [V],B time_s,B [V]")
    assert B_OFF not in result.stderr
    assert service.bench.asked == ["fluke123"] and "QW 21" in service.port().log

    data = out_json("-i", "fluke123", "capture")
    assert sorted(data["channels"]) == ["A", "B"] and data["triggered"] is True
    assert data["channels"]["A"]["unit"] == "V" and data["channels"]["A"]["points"] > 1


def test_i_fluke_capture_plot(service, tmp_path):
    pytest.importorskip("matplotlib")
    plot = tmp_path / "trace.png"
    ok("-i", "fluke123", "capture", "--plot", str(plot))
    assert plot.read_bytes().startswith(b"\x89PNG")


@pytest.mark.parametrize("args, named", [(["--points", "4k"], "--points"), (["--wait", "9"], "--wait")])
def test_i_fluke_capture_refuses_scope_options_before_opening(service, args, named):
    result = run("-i", "fluke123", "capture", *args)
    assert result.exit_code == 2
    assert named in result.stderr and "Fluke" in result.stderr
    assert service.bench.asked == []


def test_i_fluke_capture_same_npz_and_csv_is_refused_before_opening(service, tmp_path):
    target = str(tmp_path / "x.npz")
    result = run("-i", "fluke123", "capture", "--npz", target, "--csv", target)
    assert result.exit_code == 2 and "same file" in result.stderr
    assert service.bench.asked == []


@pytest.mark.parametrize("through_service", [True, False])
def test_i_fluke_capture_b_unavailable_falls_back_to_a(configured, make_service, rejects, tmp_path,
                                                       through_service):
    if through_service:
        make_service()
    fake = [] if through_service else ["--fake"]
    rejects({"QW 21": 2, "QM 21": 2})
    npz = tmp_path / "a.npz"
    result = ok(*fake, "-i", "fluke123", "capture", "--npz", str(npz))
    assert B_OFF in result.stderr and B_OFF not in result.stdout
    assert sorted(Capture.load(npz).traces) == [1]
    assert "captured A" in result.stdout and "B:" not in result.stdout

    result = ok(*fake, "--json", "-i", "fluke123", "capture")
    assert list(json.loads(result.stdout)["channels"]) == ["A"] and B_OFF in result.stderr


@pytest.mark.parametrize("refused, shown", [
    ({"QW 21": 2}, "Fluke QW 21 rejected (acknowledge 2)"),                     # B's reading works
    ({"QW 21": 3, "QM 21": 2}, "Fluke QW 21 rejected (acknowledge 3)"),         # not the B-is-off refusal
    ({"QW 21": 2, "QM 21": 3}, "Fluke QW 21 rejected (acknowledge 2)"),         # no evidence that B is off
    ({"QW 11": 2, "QM 21": 2}, "Fluke QW 11 rejected (acknowledge 2)"),         # not B's waveform
])
def test_i_fluke_capture_b_rejected_for_other_reason_is_an_error(service, rejects, tmp_path, refused, shown):
    rejects(refused)
    npz = tmp_path / "a.npz"
    result = run("-i", "fluke123", "capture", "--npz", str(npz))
    assert result.exit_code == 2
    assert shown in result.stderr and B_OFF not in result.stderr
    assert not npz.exists()
    assert service.port().log.count("QW 11") <= 1               # no second capture was tried


def test_i_fluke_capture_roll_mode_is_an_error(service, tmp_path):
    service.port().mode = "roll"
    npz = tmp_path / "a.npz"
    result = run("-i", "fluke123", "capture", "--npz", str(npz))
    assert result.exit_code == 2
    assert "QW 11" in result.stderr and B_OFF not in result.stderr
    assert not npz.exists() and "QW 21" not in service.port().log


# ---- -i with a Fluke: measure and watch ---------------------------------------------------------------

def test_i_fluke_measure_json(service):
    assert out_json("-i", "fluke123", "measure", "A", "main", "sub") == {"A.main": 0.361, "A.sub": -0.003}
    assert out_json("-i", "fluke123", "measure", "ch2", "MAIN", "max") == {"B.main": 2.452, "B.max": None}
    text = ok("-i", "fluke123", "measure", "a", "main", "max").stdout
    assert text.splitlines() == ["A main = 0.361", "A max = --"]


@pytest.mark.parametrize("given, letter", [("A", "A"), ("b", "B"), ("1", "A"), ("2", "B"), ("CH1", "A"),
                                           ("ch2", "B")])
def test_i_fluke_channel_names(configured, given, letter):
    assert list(out_json("--fake", "-i", "fluke123", "measure", given, "main")) == [f"{letter}.main"]


@pytest.mark.parametrize("args, named", [
    (["measure", "C", "main"], "A or B"),
    (["measure", "A", "freq"], "'freq'"),
    (["measure", "A", "main", "--computed"], "--computed"),
    (["measure", "A", "main", "--enable"], "--enable"),
    (["watch", "A", "main", "--computed", "--count", "1"], "--computed"),
    (["watch", "A", "vpp", "--count", "1"], "'vpp'"),
])
def test_i_fluke_measure_usage_errors_open_nothing(service, args, named):
    result = run("-i", "fluke123", *args)
    assert result.exit_code == 2
    assert named in result.stderr
    assert service.bench.asked == [] and service.meters()["fluke123"]["holder"] is None


def test_i_fluke_watch_count(service, monkeypatch):
    sleeps = []
    monkeypatch.setattr(cli.time, "sleep", sleeps.append)
    monkeypatch.setattr(cli.time, "strftime", lambda fmt: "12:00:00")
    result = ok("--json", "-i", "fluke123", "watch", "A", "main", "--every", "0.25", "--count", "3")
    assert [json.loads(line) for line in result.stdout.splitlines()] == [{"time": "12:00:00",
                                                                         "A.main": 0.361}] * 3
    assert sleeps.count(0.25) == 2                      # between readings only
    text = ok("-i", "fluke123", "watch", "B", "main", "sub", "--every", "0", "--count", "2").stdout
    assert text.splitlines() == ["12:00:00  B main=2.452  B sub=2.472"] * 2


def test_i_fluke_watch_ends_on_ctrl_c_with_exit_0(configured, monkeypatch):
    def interrupt(seconds):
        if seconds == 0.25:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli.time, "sleep", interrupt)
    result = ok("--fake", "-i", "fluke123", "watch", "A", "main", "--every", "0.25")
    assert "A main=0.361" in result.stdout


def test_i_fluke_global_fake_starts_no_service(configured):
    assert out_json("--fake", "-i", "fluke123", "measure", "A", "main") == {"A.main": 0.361}


def test_i_fluke_direct_uses_the_configured_port(configured, direct_opens):
    result = run("--direct", "-i", "fluke123", "measure", "A", "main")
    assert result.exit_code == 2 and "opened directly" in result.stderr
    assert direct_opens == ["COM6"]


@pytest.mark.parametrize("args", [
    ["info"], ["get", "ch1"], ["set", "timebase", "scale=1m"], ["check", "A", "freq", "1..2"],
    ["raw", "*IDN?"], ["spectrum", "A"], ["find", "A", "gaps"], ["gen", "off"],
])
def test_unsupported_command_lists_available(service, args):
    result = run("-i", "fluke123", *args)
    assert result.exit_code == 2
    assert (f"{args[0]} is not available on Fluke 123 "
            "(available: capture, measure, watch, fluke, log)") in result.stderr
    assert service.bench.asked == []
    assert service.service.status_v2()["clients"] == []


# ---- status -------------------------------------------------------------------------------------------

def test_status_lists_instruments(service):
    holder = service.hold(name="bench script")
    data = out_json("status")
    assert list(data) == ["instruments"] and list(data["instruments"]) == ["hantek", "fluke123"]
    meter = data["instruments"]["fluke123"]
    assert (meter["port"], meter["state"], meter["holder"]["name"]) == ("COM6", "closed", "bench script")
    lines = ok("status").stdout.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("hantek") and "free" in lines[0]
    assert lines[1].startswith("fluke123") and "COM6" in lines[1] and "closed" in lines[1]
    assert "held by bench script (PID 1234)" in lines[1]
    assert service.bench.asked == []                    # asking never touches a meter
    holder.close()


def test_status_shows_a_slot_error(service):
    service.bench.failures.append(OSError("could not open port 'COM6'"))
    assert run("-i", "fluke123", "measure", "A", "main").exit_code == 2
    line = ok("status").stdout.splitlines()[1]
    assert "error" in line and "could not open port 'COM6'" in line


def test_status_without_a_service_starts_none():
    result = ok("status")
    assert result.stdout.strip() == NOT_RUNNING
    result = ok("--json", "status")
    assert json.loads(result.stdout) == {"instruments": {}}
    assert result.stderr.strip() == NOT_RUNNING


def test_status_with_v1_service(old_service):
    result = ok("status")
    (line,) = result.stdout.splitlines()
    assert line.startswith("hantek") and "held by H (PID 99)" in line
    assert result.stderr.strip() == OLD_NOTICE

    result = ok("--json", "status")
    data = json.loads(result.stdout)
    assert data["protocol"] == 1 and list(data["instruments"]) == ["hantek"]
    hantek = data["instruments"]["hantek"]
    assert list(hantek) == ["usb", "resource", "holder", "waiting"]
    assert hantek["holder"]["name"] == "H" and hantek["usb"] == "open"
    assert result.stderr.strip() == OLD_NOTICE
    assert old_service.hellos() == []


# ---- instruments --------------------------------------------------------------------------------------

@pytest.fixture
def scanned(monkeypatch):
    """What a scan finds. (The scan itself is the registry's.)"""
    found = []

    monkeypatch.setattr(registry, "scan", lambda: list(found))
    return lambda *ports: found.extend(registry.Found("fluke123", port, "FLUKE 123;V02.04") for port in ports)


def test_instruments_json_outputs(scanned):
    assert out_json("instruments", "list") == [
        {"id": "hantek", "model": "dso2d15", "port": None, "state": "unknown"}]
    result = ok("--json", "instruments", "add", "fluke123", "com6")
    assert json.loads(result.stdout) == {"id": "fluke123", "model": "fluke123", "port": "COM6"}
    assert result.stderr == "", "no service runs: nothing has to be started again"
    assert out_json("instruments", "add", "fluke123", "COM7", "--id", "bench")["id"] == "bench"
    assert out_json("instruments", "list")[1:] == [
        {"id": "fluke123", "model": "fluke123", "port": "COM6", "state": "unknown"},
        {"id": "bench", "model": "fluke123", "port": "COM7", "state": "unknown"}]
    assert out_json("instruments", "remove", "bench") == {"removed": "bench"}
    assert [c.id for c in load_instruments()] == ["hantek", "fluke123"]
    scanned("COM8")
    assert out_json("instruments", "scan") == [
        {"model": "fluke123", "port": "COM8", "identity": "FLUKE 123;V02.04"}]
    assert [c.id for c in load_instruments()] == ["hantek", "fluke123"]


def test_instruments_text_outputs(scanned):
    assert ok("instruments", "scan").stdout.strip() == "no new instruments found"
    assert "added fluke123: Fluke 123 on COM6" in ok("instruments", "add", "fluke123", "COM6").stdout
    lines = ok("instruments", "list").stdout.splitlines()
    assert lines[0].startswith("hantek") and lines[1].startswith("fluke123") and "COM6" in lines[1]
    assert "removed fluke123" in ok("instruments", "remove", "fluke123").stdout
    scanned("COM8", "COM9")
    text = ok("instruments", "scan", "--add").stdout
    assert "FLUKE 123;V02.04" in text
    assert "added fluke123: Fluke 123 on COM8" in text and "added fluke123-2: Fluke 123 on COM9" in text
    assert [(c.id, c.port) for c in load_instruments()[1:]] == [("fluke123", "COM8"), ("fluke123-2", "COM9")]


@pytest.mark.parametrize("args, shown", [
    (["add", "fluke123", "COM6"], "already used"),
    (["add", "dso2d15", "COM9"], "unknown model"),
    (["add", "fluke123", "LPT1"], "invalid port"),
    (["remove", "hantek"], "built in"),
    (["remove", "nobody"], "no instrument 'nobody'"),
])
def test_failed_changes_are_exit_2_and_do_not_reload(service, args, shown):
    result = run("instruments", *args)
    assert result.exit_code == 2
    assert shown in result.stderr and "Traceback" not in result.output and SAVED_NOTICE not in result.output
    assert service.reloads == 0


def test_list_and_scan_do_not_reload(service, scanned):
    assert [entry["state"] for entry in out_json("instruments", "list")] == ["closed", "closed"]
    ok("instruments", "scan")
    ok("instruments", "scan", "--add")                  # nothing found, so nothing changed
    scanned("COM8")
    ok("instruments", "scan")                           # found, but not added
    assert service.reloads == 0
    ok("instruments", "scan", "--add")
    assert service.reloads == 1
    assert sorted(service.meters()) == ["fluke123", "fluke123-2"]


def test_scan_add_reloads_what_it_added_before_a_failure(service, scanned):
    scanned("COM8", "COM6")                             # COM6 is taken: the second add fails
    result = run("instruments", "scan", "--add")
    assert result.exit_code == 2 and "already used" in result.stderr
    assert service.reloads == 1 and sorted(service.meters()) == ["fluke123", "fluke123-2"]


@pytest.mark.parametrize("text", [False, True])
def test_scan_add_json_writes_nothing_if_an_add_fails(service, scanned, text):
    scanned("COM8", "COM6")                             # COM6 is taken: the second add fails
    result = run(*([] if text else ["--json"]), "instruments", "scan", "--add")
    assert result.exit_code == 2 and "already used" in result.stderr
    assert service.reloads == 1                         # the first one was added, and the service told
    if text:
        assert "added fluke123-2: Fluke 123 on COM8" in result.stdout
    else:
        assert result.stdout == ""


def test_scan_add_json_writes_its_result_after_the_additions(configured, scanned, monkeypatch):
    scanned("COM8")
    done = []
    add, emit = cli.add_instrument, cli._emit

    monkeypatch.setattr(cli, "add_instrument", lambda *a, **k: done.append("add") or add(*a, **k))
    monkeypatch.setattr(cli, "_emit", lambda *a: done.append("emit") or emit(*a))
    assert out_json("instruments", "scan", "--add") == [
        {"model": "fluke123", "port": "COM8", "identity": "FLUKE 123;V02.04"}]
    assert done == ["add", "emit"]


def test_list_state_is_unknown_for_what_the_service_does_not_have(service):
    add_instrument("fluke123", "COM7")                  # the service has not been told
    states = {entry["id"]: entry["state"] for entry in out_json("instruments", "list")}
    assert states == {"hantek": "closed", "fluke123": "closed", "fluke123-2": "unknown"}


def test_add_remove_reload_service(service):
    result = ok("instruments", "add", "fluke123", "COM7", "--id", "second")
    assert SAVED_NOTICE not in result.output
    assert service.reloads == 1
    assert {i: e["port"] for i, e in service.meters().items()} == {"fluke123": "COM6", "second": "COM7"}
    result = ok("instruments", "remove", "second")
    assert SAVED_NOTICE not in result.output
    assert service.reloads == 2 and list(service.meters()) == ["fluke123"]
    wait_until(lambda: service.service.status_v2()["clients"] == [])
    assert service.service.status_v2()["instruments"]["hantek"]["holder"] is None


def test_telling_the_service_never_waits_for_the_scope(service):
    holder = raw_client(service.ep, name="pytest")      # holds the Hantek
    service.sockets.append(holder)
    assert Bg(lambda: ok("instruments", "add", "fluke123", "COM7")).get(10)
    assert service.reloads == 1


def test_old_service_is_not_asked_to_reload(old_service):
    result = ok("instruments", "add", "fluke123", "COM6")
    assert SAVED_NOTICE in result.stderr
    assert old_service.hellos() == []                   # a hello would queue for its scope
    assert [r["op"] for r in old_service.requests] == ["subscribe"] * len(old_service.requests)


def test_a_reload_the_service_refuses_is_reported_and_the_change_kept(service, monkeypatch):
    def refuse():
        raise OSError("the file is locked")

    monkeypatch.setattr(service.service, "_load_registry", refuse)
    result = ok("instruments", "add", "fluke123", "COM7")
    assert "the file is locked" in result.stderr and SAVED_NOTICE in result.stderr
    assert [c.port for c in load_instruments()[1:]] == ["COM6", "COM7"]


@pytest.mark.parametrize("change", ["add", "remove"])
def test_a_reload_that_finds_the_list_locked_is_not_called_saved_for_a_restart(service, monkeypatch, change):
    def locked():
        raise DsoError(registry.RELOAD_LOCKED)

    monkeypatch.setattr(service.service, "reload_instruments", locked)
    args = ["add", "fluke123", "COM7"] if change == "add" else ["remove", "fluke123"]
    result = run("instruments", *args)
    assert result.exit_code == 0                        # the change itself is made
    assert "reload failed" in result.stderr and registry.RELOAD_LOCKED in result.stderr
    assert SAVED_NOTICE not in result.output and "restart" not in result.output
    assert [c.port for c in load_instruments()[1:]] == (["COM6", "COM7"] if change == "add" else [])


def test_the_lock_message_is_the_services(service, monkeypatch):
    """Through the wire, from a service that really finds the list locked."""
    monkeypatch.setattr(server, "_REGISTRY_LOCK_WAIT_S", 0.1)
    real = service.service.reload_instruments

    def while_locked():
        with registry.registry_lock(wait_s=0):          # taken between the CLI's add and the reload
            return real()

    monkeypatch.setattr(service.service, "reload_instruments", while_locked)
    result = run("instruments", "add", "fluke123", "COM7")
    assert "reload failed" in result.stderr and "locked by another MetriDeck program" in result.stderr
    assert SAVED_NOTICE not in result.output


# ---- the fluke group ----------------------------------------------------------------------------------

def test_fluke_group_uses_service_by_default(service, tmp_path):
    port = service.port()
    port.arm("QP 0,0")
    shot = tmp_path / "screen.png"
    running = Bg(lambda: run("fluke", "screen", str(shot)))
    assert port.entered.wait(10), "the CLI never asked the service's meter for its screen"
    holder = service.service.status_v2()["instruments"]["fluke123"]["holder"]
    assert holder["name"] == "metrideck fluke screen" and holder["kind"] == "client"
    port.gate.set()
    result = running.get(20)
    assert result.exit_code == 0, result.output
    assert shot.read_bytes().startswith(b"\x89PNG")
    wait_until(lambda: service.meters()["fluke123"]["holder"] is None)


@pytest.mark.parametrize("args, env", [
    (["--port", "com6"], None),
    (["--port", "\\\\.\\COM6"], None),
    ([], "COM6"),
])
def test_fluke_group_configured_port_goes_through_the_service(service, monkeypatch, direct_opens, args, env):
    if env:
        monkeypatch.setenv("METRIDECK_FLUKE_PORT", env)
    assert ok("fluke", *args, "id").stdout.startswith("FLUKE 123")
    assert service.bench.asked == ["fluke123"] and direct_opens == []


@pytest.mark.parametrize("env", ["COM6", "COM9"])      # the other meter's port, and nobody's
def test_fluke_group_i_beats_the_port_variable(configured, make_service, monkeypatch, direct_opens, env):
    add_instrument("fluke123", "COM7")
    service = make_service()
    monkeypatch.setenv("METRIDECK_FLUKE_PORT", env)
    ok("-i", "fluke123-2", "fluke", "id")
    assert service.bench.asked == ["fluke123-2"] and direct_opens == []


@pytest.mark.parametrize("args", [["-i", "fluke123-2", "fluke", "--direct"],
                                  ["--direct", "-i", "fluke123-2", "fluke"]])
def test_fluke_group_i_beats_the_port_variable_when_direct(configured, monkeypatch, direct_opens, args):
    add_instrument("fluke123", "COM7")
    monkeypatch.setenv("METRIDECK_FLUKE_PORT", "COM9")
    result = run(*args, "id")
    assert result.exit_code == 2 and direct_opens == ["COM7"]       # the named meter's port
    result = run(*args, "--port", "COM8", "id")
    assert direct_opens == ["COM7", "COM8"]                         # --port is as it was


def repoint_without_reload(ident, port):
    """The registry on disk changes; the running service has not been told."""
    remove_instrument(ident)
    add_instrument("fluke123", port, id=ident)


@pytest.mark.parametrize("args", [
    ["fluke", "--port", "COM6", "id"],
    ["fluke", "--port", "COM6", "clear-memory", "--yes"],
    ["fluke", "--port", "COM6", "power", "off"],
    ["fluke", "--port", "com6", "reset"],
    ["fluke", "id"],
    ["-i", "fluke123", "fluke", "id"],
    ["-i", "fluke123", "measure", "A", "main"],
])
def test_a_meter_the_service_has_on_another_port_is_not_touched(make_service, direct_opens, args):
    """`--port COM6` (or the registry) says COM6, but the running service still has that id on COM7."""
    add_instrument("fluke123", "COM7")
    service = make_service()
    repoint_without_reload("fluke123", "COM6")
    result = run(*args)
    assert result.exit_code == 2, result.output
    assert ("instrument 'fluke123' is on COM7 in the running service, not COM6 (the registry changed; run "
            "metrideck instruments list)") in result.stderr
    assert result.stdout == ""
    assert service.bench.asked == [] and direct_opens == []             # not a byte to the meter on COM7
    assert service.service.status_v2()["clients"] == []


def test_fluke_group_unconfigured_port_is_direct(service, direct_opens):
    result = run("fluke", "--port", "COM9", "id")
    assert result.exit_code == 2 and "opened directly" in result.stderr
    assert direct_opens == ["COM9"] and service.bench.asked == []


@pytest.mark.parametrize("args", [["fluke", "--direct", "--port", "COM6"],
                                  ["--direct", "fluke", "--port", "COM6"]])
def test_fluke_group_direct_opens_the_port_itself(configured, direct_opens, args):
    result = run(*args, "id")
    assert result.exit_code == 2 and "opened directly" in result.stderr
    assert direct_opens == ["COM6"]


def test_fluke_group_direct_is_refused_while_the_service_holds_the_port(service, monkeypatch):
    ok("fluke", "id")                                   # the service now has COM6 open
    monkeypatch.setattr(Fluke123, "open", lambda *a, **k: pytest.fail("the port was opened"))
    for command in (["id"], ["power", "on"]):
        result = run("fluke", "--direct", "--port", "COM6", *command)
        assert result.exit_code == 2
        assert "COM6 is open in the MetriDeck service" in result.stderr


def test_fluke_group_direct_needs_a_port(configured, direct_opens):
    result = run("fluke", "--direct", "id")
    assert result.exit_code == 2 and "no meter port" in result.stderr
    assert direct_opens == []


@pytest.mark.parametrize("args", [[], ["--port", "COM6"]])
def test_fluke_power_on_is_refused_through_the_service(service, args):
    result = run("fluke", *args, "power", "on")
    assert result.exit_code == 2 and POWER_ON in result.stderr
    assert service.bench.asked == [] and service.service.status_v2()["clients"] == []


def test_fluke_power_on_direct(configured, monkeypatch):
    switched = []
    monkeypatch.setattr(Fluke123, "switch_on", lambda port, **kwargs: switched.append((port, kwargs)))
    ok("fluke", "--direct", "--port", "COM6", "power", "on")
    ok("fluke", "--port", "COM9", "power", "on")        # no instrument is configured on COM9
    assert [port for port, _ in switched] == ["COM6", "COM9"]


def test_fluke_power_off_goes_through_the_service(service):
    result = ok("fluke", "power", "off")
    assert "switched off" in result.stdout
    assert service.port().log[-1] == "GD" and not service.port().is_open


def test_fluke_group_waits_for_the_meter_in_its_own_words(service):
    service.hold(name="bench script")
    result = run("--wait-scope", "0.2", "fluke", "id")
    assert result.exit_code == 2
    assert "waiting for bench script (PID 1234) to finish with the meter" in result.stderr
    assert "scope" not in result.stderr.split("\n")[0]

    result = run("--wait-scope", "0.2", "-i", "fluke123", "measure", "A", "main")
    assert result.exit_code == 2 and "finish with the meter" in result.stderr


def test_fluke_group_fake_is_the_local_meter(service):
    assert ok("fluke", "--fake", "id").stdout.startswith("FLUKE 123")
    assert service.bench.asked == []


def test_fluke_group_ambiguous_or_missing_instrument(make_service, direct_opens):
    result = run("fluke", "id")
    assert result.exit_code == 2 and NO_FLUKE in result.stderr

    result = run("-i", "hantek", "fluke", "id")
    assert result.exit_code == 2 and "-i must name a Fluke" in result.stderr

    add_instrument("fluke123", "COM6")
    add_instrument("fluke123", "COM7")
    service = make_service()
    result = run("fluke", "id")
    assert result.exit_code == 2
    assert "fluke123, fluke123-2" in result.stderr and "-i" in result.stderr
    assert service.bench.asked == [] and direct_opens == []

    ok("-i", "fluke123-2", "fluke", "id")
    ok("fluke", "--port", "COM7", "id")
    ok("-i", "fluke123-2", "fluke", "--port", "COM7", "id")
    assert service.bench.asked == ["fluke123-2"]        # one port, kept open

    result = run("-i", "hantek", "fluke", "id")
    assert result.exit_code == 2 and "-i must name a Fluke" in result.stderr


@pytest.mark.parametrize("port", ["COM6", "COM9"])
def test_fluke_group_refuses_a_port_that_is_not_the_named_instruments(configured, make_service, direct_opens,
                                                                     port):
    add_instrument("fluke123", "COM7")
    service = make_service()
    result = run("-i", "fluke123-2", "fluke", "--port", port, "id")
    assert result.exit_code == 2
    assert "fluke123-2" in result.stderr and "COM7" in result.stderr and port in result.stderr
    assert service.bench.asked == [] and direct_opens == []


def test_fluke_group_capture_through_the_service(service, tmp_path):
    ok("fluke", "capture", "AB", "--npz", str(tmp_path / "t"))
    assert sorted(Capture.load(tmp_path / "t.npz").traces) == [1, 2]
    assert np.isfinite(Capture.load(tmp_path / "t.npz").traces[1].volts).all()


def test_an_instrument_has_a_port_or_an_address():
    result = CliRunner().invoke(main, ["instruments", "add", "siglent-sdm3045x", "COM6", "--address", "tcp://192.0.2.1:5025"])
    assert result.exit_code == 2 and "COM6" in result.stderr and load_instruments()[1:] == []


def test_options_are_numbers_only_if_nothing_is_lost(monkeypatch):
    seen = {}

    def add(model, port, **kw):
        seen.update(kw["options"])
        return registry.InstrumentConfig("x", model, port)
    monkeypatch.setattr("metrideck.cli.add_instrument", add)
    ok("instruments", "add", "fluke123", "COM6", *(part for item in ("a=00123", "b=5", "c=0.5", "d=nan", "e=true", "f=-3")
                                                  for part in ("--option", item)))
    assert seen == {"a": "00123", "b": 5, "c": 0.5, "d": "nan", "e": True, "f": -3}


@pytest.mark.parametrize("port, valid", [("/dev/serial0", True), ("/dev/pts/3", True), ("/dev/rfcomm0", True),
                                         ("/dev/ttyUSB0", True), ("/dev/tty", False), ("/dev/serial", False),
                                         ("/dev/pts/../sda", False), ("/dev/sda", False)])
def test_names_of_serial_ports_on_linux(port, valid):
    assert registry._valid_port(port) is valid


@pytest.mark.parametrize("text, number", [("1M", 1_000_000), ("115k", 115_000), ("115K", 115_000), ("0x55", 0x55), ("0X1F", 31),
                                          ("9600", 9600)])
def test_whole_numbers_as_people_write_them(text, number):
    from metrideck.cli import _parse_int
    assert _parse_int(text) == number


def test_a_thousandth_is_no_whole_number():
    from metrideck.cli import _parse_int
    with pytest.raises(ValueError):
        _parse_int("1m")
