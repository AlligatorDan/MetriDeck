"""Model descriptions and the on-disk instrument registry."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

import pytest

from metrideck import hardware as hw
from metrideck.cli import main
from metrideck.instruments import registry
from metrideck.instruments.fluke.f123 import READING_FIELDS
from metrideck.instruments.models import MODELS
from metrideck.instruments.registry import (HANTEK, InstrumentConfig, add_instrument, instruments_path,
                                            load_instruments, normalize_port, remove_instrument)
from metrideck.service import launch
from metrideck.service.endpoint import Endpoint


@pytest.fixture
def reg(tmp_path):
    return tmp_path / "instruments.json"


def _write(path: Path, *entries) -> None:
    path.write_text(json.dumps({"format": 1, "instruments": list(entries)}), encoding="utf-8")


def _entry(id="fluke123", model="fluke123", port="COM6") -> dict:
    return {"id": id, "model": model, "port": port}


def test_missing_file_gives_only_hantek(reg):
    assert HANTEK == InstrumentConfig("hantek", "dso2d15", None)
    assert load_instruments(reg) == [HANTEK]
    assert load_instruments(reg, strict=True) == [HANTEK]
    assert not reg.exists()


def test_add_list_remove_roundtrip(tmp_path):
    reg = tmp_path / "new-folder" / "instruments.json"      # the first add creates the folder
    first = add_instrument("fluke123", "COM6", path=reg)
    assert first == InstrumentConfig("fluke123", "fluke123", "COM6")
    assert json.loads(reg.read_text(encoding="utf-8")) == {
        "format": 1, "instruments": [{"id": "fluke123", "model": "fluke123", "port": "COM6"}]}
    second = add_instrument("fluke123", "COM7", path=reg)
    third = add_instrument("fluke123", "COM8", path=reg)
    bench = add_instrument("fluke123", "COM999", id="bench-meter", path=reg)
    assert (second.id, third.id, bench.id) == ("fluke123-2", "fluke123-3", "bench-meter")
    assert load_instruments(reg, strict=True) == [HANTEK, first, second, third, bench]
    remove_instrument("fluke123-2", path=reg)
    assert load_instruments(reg) == [HANTEK, first, third, bench]
    assert add_instrument("fluke123", "COM7", path=reg).id == "fluke123-2"    # the freed id is the next default
    with pytest.raises(ValueError, match="nothing"):
        remove_instrument("nothing", path=reg)
    assert sorted(p.name for p in reg.parent.iterdir()) == ["instruments.json", "instruments.json.lock"]


def test_refuses_duplicate_port_unknown_model_reserved_id(reg):
    add_instrument("fluke123", "COM6", path=reg)
    before = reg.read_bytes()
    refused = [
        (("fluke123", "COM6"), {}, "COM6"),                            # duplicate port
        (("fluke999", "COM7"), {}, "fluke999"),                        # unknown model
        (("dso2d15", "COM7"), {}, "dso2d15"),                          # known, but not addable
        (("fluke123", "COM7"), {"id": "hantek"}, "reserved"),
        (("fluke123", "COM7"), {"id": "fluke123"}, "already used"),    # duplicate id
        (("fluke123", "COM7"), {"id": ""}, "invalid id"),
        (("fluke123", "COM7"), {"id": "-x"}, "invalid id"),
        (("fluke123", "COM7"), {"id": "Bench"}, "invalid id"),
        (("fluke123", "COM7"), {"id": "a_b"}, "invalid id"),
        (("fluke123", "COM7"), {"id": "a\n"}, "invalid id"),
        (("fluke123", "COM7"), {"id": "a" * 33}, "invalid id"),
    ]
    for args, kwargs, match in refused:
        with pytest.raises(ValueError, match=match):
            add_instrument(*args, path=reg, **kwargs)
        assert reg.read_bytes() == before, (args, kwargs)
    assert add_instrument("fluke123", "COM7", id="a" * 32, path=reg).id == "a" * 32


@pytest.mark.parametrize("port", ["", "LPT1", "COM0", "COM1000", "COM06", "COM6\n", " COM6",
                                  "/dev/null", "/dev/ttyUSB0\n", "/dev/tty/../passwd", "/dev/ttyUSB0/", "/tmp/tty0"])
def test_refuses_invalid_port(reg, port):
    with pytest.raises(ValueError, match="invalid port"):
        add_instrument("fluke123", port, path=reg)
    assert not reg.exists()
    _write(reg, _entry(port=port))                         # the same rule when loading
    assert load_instruments(reg) == [HANTEK]
    with pytest.raises(ValueError, match="invalid port"):
        load_instruments(reg, strict=True)


@pytest.mark.parametrize("port", [
    "/dev/ttyUSB0",
    "/dev/ttyACM0",
    "/dev/cu.usbmodem14101",
    "/dev/serial/by-id/usb-STMicroelectronics_OpenLCR-if00",
])
def test_accepts_posix_serial_ports_preserving_case(reg, port):
    assert normalize_port(port) == port
    added = add_instrument("openlcr", port, path=reg)
    assert added.port == port
    assert load_instruments(reg, strict=True)[1].port == port


def test_ports_normalized(reg):
    assert normalize_port("com6") == normalize_port("\\\\.\\COM6") == normalize_port("\\\\.\\com6") == "COM6"
    assert add_instrument("fluke123", "com6", path=reg).port == "COM6"
    with pytest.raises(ValueError, match="COM6"):
        add_instrument("fluke123", "\\\\.\\COM6", path=reg)
    _write(reg, _entry(port="\\\\.\\com12"))               # a hand-written file is normalized on load too
    assert load_instruments(reg, strict=True)[1].port == "COM12"
    _write(reg, _entry("a", port="com6"), _entry("b", port="\\\\.\\COM6"))
    assert [c.id for c in load_instruments(reg)] == ["hantek", "a"]


def test_hantek_cannot_be_removed(reg):
    with pytest.raises(ValueError, match="hantek"):
        remove_instrument("hantek", path=reg)
    assert load_instruments(reg) == [HANTEK]


@pytest.mark.parametrize("content", [
    b"not json{", b"\xff\xfe\x00garbage", b"[]", b'{"instruments": []}', b'{"format": 2, "instruments": []}',
    b'{"format": 1}', b'{"format": 1, "instruments": {}}', b'{"format": true, "instruments": []}'])
def test_registry_tolerates_bad_file(reg, caplog, content):
    reg.write_bytes(content)
    with caplog.at_level(logging.WARNING, logger="metrideck"):
        assert load_instruments(reg) == [HANTEK]
    assert any(str(reg) in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)
    with pytest.raises(ValueError) as e:
        load_instruments(reg, strict=True)
    assert str(reg) in str(e.value)
    for mutate in (lambda: add_instrument("fluke123", "COM7", path=reg),
                   lambda: remove_instrument("fluke123", path=reg)):
        with pytest.raises(ValueError):
            mutate()
        assert reg.read_bytes() == content                 # never overwritten


def test_a_file_held_open_for_a_moment_is_read_and_written_after_a_retry(reg, monkeypatch):
    """Task 1 review: Windows refuses a file another program has open; a lenient read then dropped every meter."""
    _write(reg, _entry())
    monkeypatch.setattr(registry, "_SHARING_PAUSE_S", 0.0)
    real_read, real_replace = Path.read_bytes, os.replace
    refusals = {"read": 2, "replace": 2}

    def read_bytes(self):
        if self == reg and refusals["read"]:
            refusals["read"] -= 1
            raise PermissionError(13, "in use", str(self))
        return real_read(self)

    def replace(src, dst):
        if Path(dst) == reg and refusals["replace"]:
            refusals["replace"] -= 1
            raise PermissionError(13, "in use", str(dst))
        return real_replace(src, dst)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    monkeypatch.setattr(os, "replace", replace)
    assert load_instruments(reg) == [HANTEK, InstrumentConfig("fluke123", "fluke123", "COM6")]
    add_instrument("fluke123", "COM7", path=reg)
    assert refusals == {"read": 0, "replace": 0}
    monkeypatch.undo()
    assert [c.port for c in load_instruments(reg)] == [None, "COM6", "COM7"]


def test_registry_tolerates_bad_file_entries(reg, caplog):
    """Only the invalid entries are skipped; a duplicate port or id keeps the first entry."""
    bad = ["text", {}, {"id": "no-port", "model": "fluke123"}, _entry("x", model=["fluke123"]),
           _entry(7, port="COM9"), _entry("y", port=9), _entry("hantek", port="COM10"),
           _entry("z", model="dso2d15", port="COM11")]
    _write(reg, _entry("good"), _entry("same-port", port="com6"), _entry("good", port="COM7"), *bad,
           _entry("later", port="COM8"))
    with caplog.at_level(logging.WARNING, logger="metrideck"):
        got = load_instruments(reg)
    assert got == [HANTEK, InstrumentConfig("good", "fluke123", "COM6"),
                   InstrumentConfig("later", "fluke123", "COM8")]
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 2 + len(bad) and all(str(reg) in m for m in messages)
    with pytest.raises(ValueError) as e:
        load_instruments(reg, strict=True)
    assert str(reg) in str(e.value) and "same-port" in str(e.value)     # names the file and the entry


def test_concurrent_adds_both_kept(reg, monkeypatch):
    real = registry.load_instruments

    def slow(*args, **kwargs):
        result = real(*args, **kwargs)
        time.sleep(0.3)            # without the lock, both threads would now write from the same old list
        return result
    monkeypatch.setattr(registry, "load_instruments", slow)
    start = threading.Barrier(2)
    errors: list[BaseException] = []

    def add(port):
        try:
            start.wait(5)
            add_instrument("fluke123", port, path=reg)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)
    threads = [threading.Thread(target=add, args=(p,)) for p in ("COM6", "COM7")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert not errors
    got = real(reg, strict=True)[1:]
    assert sorted(c.port for c in got) == ["COM6", "COM7"]
    assert sorted(c.id for c in got) == ["fluke123", "fluke123-2"]


def test_relative_override_resolved(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", "reg.json")
    path = instruments_path()
    assert path.is_absolute() and path == (tmp_path / "reg.json").resolve()
    add_instrument("fluke123", "COM6")                     # no path argument: the override is used
    assert path.exists() and [c.port for c in load_instruments()] == [None, "COM6"]
    remove_instrument("fluke123")
    assert load_instruments() == [HANTEK]
    monkeypatch.delenv("METRIDECK_INSTRUMENTS")
    calls = []
    monkeypatch.setattr(registry.platformdirs, "user_config_path",
                        lambda *a, **kw: calls.append((a, kw)) or (tmp_path / "appdata" / "MetriDeck"))
    assert instruments_path() == (tmp_path / "appdata" / "MetriDeck" / "instruments.json").absolute()
    assert calls == [(("MetriDeck",), {"appauthor": False, "roaming": True})]


def test_start_service_passes_absolute_registry(tmp_path, monkeypatch):
    spawned: list[dict] = []
    monkeypatch.setattr(launch.subprocess, "Popen", lambda args, **kw: spawned.append(kw))
    monkeypatch.setattr(launch, "find_service", lambda directory=None: Endpoint(1, "t", os.getpid()))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", "reg.json")
    service = tmp_path / "service"
    launch.start_service(service)
    assert spawned[0]["cwd"] == str(service)               # the child runs elsewhere: the path must be absolute
    assert spawned[0]["env"]["METRIDECK_INSTRUMENTS"] == str((tmp_path / "reg.json").resolve())
    monkeypatch.delenv("METRIDECK_INSTRUMENTS")
    monkeypatch.setattr(registry.platformdirs, "user_config_path",
                        lambda *a, **kw: tmp_path / "appdata" / "MetriDeck")
    launch.start_service(service)
    assert spawned[1]["env"]["METRIDECK_INSTRUMENTS"] == str(
        (tmp_path / "appdata" / "MetriDeck" / "instruments.json").absolute())


def test_models_describe_fluke_and_hantek():
    # the 190 Series II models are here so a service slot or a named port can be driven, and are never addable
    assert set(MODELS) == {
        "dso2d15",
        "fluke123", "fluke124", "fluke125",
        "fluke190", "fluke190-2ch",
        "fluke199c", "fluke192c", "fluke196c", "fluke215c", "fluke225c",
        "openlcr",
    }
    scope, meter, lcr = MODELS["dso2d15"], MODELS["fluke123"], MODELS["openlcr"]

    assert (scope.id, scope.display_name, scope.connection) == ("dso2d15", "Hantek DSO2D15", "usb")
    assert scope.channels == ("CH1", "CH2")
    assert scope.captures == frozenset({"normal"})
    assert scope.readings == tuple(f"ch{c}.{i}" for c in (1, 2) for i in hw.MEASURE_ITEMS)
    assert scope.actions == frozenset(main.commands)
    assert (scope.has_generator, scope.decodable_setup, scope.addable) == (True, False, False)
    assert scope.tested_firmware == "3.0.0(230831.00)"

    assert (meter.id, meter.display_name, meter.connection) == ("fluke123", "Fluke 123", "serial")
    assert meter.channels == ("A", "B")
    assert meter.captures == frozenset({"normal", "minmax", "trend"})
    assert meter.readings == tuple(READING_FIELDS)
    assert meter.actions == frozenset({"capture", "measure", "watch", "fluke", "log"})
    assert (meter.has_generator, meter.decodable_setup, meter.addable) == (False, True, True)
    assert meter.tested_firmware == "V02.04"

    # Protocol-compatible family siblings are explicitly unlabeled as tested hardware
    for sibling in ("fluke124", "fluke125", "fluke192c", "fluke196c", "fluke215c", "fluke225c"):
        assert MODELS[sibling].addable is True
        assert MODELS[sibling].tested_firmware is None
    assert MODELS["fluke199c"].tested_firmware == "V08.04"

    assert (lcr.id, lcr.connection, lcr.channels, lcr.addable) == ("openlcr", "serial", (), True)
    assert lcr.readings == ("primary", "secondary", "z", "theta")
    assert lcr.tested_firmware == "OpenLCR v1.0.0"

    with pytest.raises(AttributeError):
        scope.addable = True                               # frozen


# ---- what a running service reports (registry.service_reported) ----------------------------------------------

def _one_service(monkeypatch, status) -> None:
    """A live endpoint and a status of the test's choosing: only the payload's shape is under test."""
    monkeypatch.setattr(registry, "read_endpoint", lambda *a: Endpoint(port=1, token="t", pid=os.getpid()))
    monkeypatch.setattr(registry, "process_alive", lambda pid: True)
    monkeypatch.setattr(launch, "fetch_status", lambda ep, timeout_s=1.0, **kw: status)


@pytest.mark.parametrize("status", [None, [], "no instruments here", {}, {"instruments": None},
                                    {"instruments": ["fluke123"]}, {"instruments": "fluke123"},
                                    {"instruments": {"fluke123": None, "bench": ["not", "an", "entry"]}},
                                    {"instruments": {"bench": {"model": 190, "port": "COM9"}}}])
def test_service_reported_takes_nothing_from_a_status_it_cannot_read(monkeypatch, status):
    """The payload is another program's bytes. Anything that is not an instrument list is no instruments at
    all, and nothing about a strange shape is ever an exception at the CLI: the instrument list alone decides."""
    _one_service(monkeypatch, status)
    assert registry.service_reported(configured=[]) == {}


def test_service_reported_keeps_the_entries_it_can_read(monkeypatch):
    """One entry that is not an entry skips only itself; `port` may be absent (the caller refuses a meter with
    no port), and the instrument list the caller passes is not overwritten by what the service says."""
    _one_service(monkeypatch, {"instruments": {
        "bench190": {"model": "fluke190", "port": "COM9"},     # a service slot the registry cannot hold
        "fluke123": {"model": "fluke123"},                     # no port: kept, and the caller decides
        "broken": "not an entry",
        7: {"model": "fluke123", "port": "COM8"},              # an id that is not a name
    }})
    reported = registry.service_reported(configured=[InstrumentConfig("fluke123-2", "fluke123", "COM6")])
    assert reported == {"bench190": InstrumentConfig("bench190", "fluke190", "COM9"),
                        "fluke123": InstrumentConfig("fluke123", "fluke123", None)}
