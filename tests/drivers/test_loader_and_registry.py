"""Tests for metrideck.drivers loader, locking, built-in ID guard, registry TCP/IPv6, service SCPI ops & RemoteScpiTransport."""
from __future__ import annotations

import sys
import threading
from dataclasses import dataclass

import pytest

from metrideck.drivers.loader import ENTRY_POINT_GROUP, DriverRegistration, DriverRegistry
from metrideck.instruments import registry
from metrideck.instruments.models import MODELS, ModelDescription, all_models, get_model
from metrideck.instruments.registry import HANTEK, InstrumentConfig
from metrideck.transport import FakeScpiTransport


def test_static_models_dict_is_untouched_while_all_models_includes_yaml_profiles():
    assert "owon-xdm1041" not in MODELS
    assert "siglent-spd3303x" not in MODELS
    merged = all_models()
    assert "dso2d15" in merged
    assert "owon-xdm1041" in merged
    assert "siglent-spd3303x" in merged
    assert get_model("owon-xdm1041") is not None
    assert get_model("owon-xdm1041").tested_firmware is None


def test_user_yaml_profile_dir_and_malformed_and_builtin_id_isolation(tmp_path):
    """M4: Malformed profiles AND profiles attempting to hijack built-in IDs are safely rejected."""
    good = tmp_path / "custom_dmm.yaml"
    good.write_text(
        """
id: custom-dmm
display_name: Custom Bench DMM
archetype: scalar_meter
connection: tcp
default_port: 5025
readings: [primary]
commands:
  read_primary:
    query: "MEAS:VOLT:DC?"
    unit: V
""",
        encoding="utf-8",
    )
    bad = tmp_path / "broken.yaml"
    bad.write_text("id: broken\nconnection: carrier_pigeon\n", encoding="utf-8")

    hijack = tmp_path / "hijack_fluke.yaml"
    hijack.write_text(
        """
id: fluke123
display_name: Fake Fluke Hijack
archetype: scalar_meter
connection: tcp
readings: [primary]
commands:
  read_primary:
    query: "MEAS?"
""",
        encoding="utf-8",
    )

    reg = DriverRegistry()
    loaded = reg.load_profile_dir(tmp_path)
    assert [p.id for p in loaded] == ["custom-dmm"]
    assert reg.get("custom-dmm") is not None
    assert reg.get("broken") is None
    assert reg.get("fluke123") is None


def test_concurrent_ensure_loaded_is_thread_safe():
    """M5: Concurrent threads calling ensure_loaded()/get() never observe an empty half-loaded registry."""
    reg = DriverRegistry()
    results: list[object] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(6)

    def worker() -> None:
        try:
            barrier.wait(timeout=5.0)
            results.append(reg.get("owon-xdm1041"))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert not errors
    assert len(results) == 6
    assert all(r is not None for r in results)


def test_entry_point_plugin_discovery(monkeypatch):
    @dataclass
    class _FakeEP:
        name: str
        value: str

        def load(self):
            def factory() -> DriverRegistration:
                desc = ModelDescription(
                    id="plugin-meter",
                    display_name="Plugin Meter",
                    connection="tcp",
                    channels=(),
                    readings=("primary",),
                    captures=frozenset(),
                    actions=frozenset({"meter"}),
                    has_generator=False,
                    decodable_setup=False,
                    addable=True,
                    capabilities=frozenset({"scalar_meter"}),
                )
                return DriverRegistration(model=desc, source="entry_point:plugin-meter")

            return factory

    import importlib.metadata

    def fake_entry_points(**kw):
        if kw.get("group") == ENTRY_POINT_GROUP:
            return [_FakeEP("plugin-meter", "fake_pkg:register")]
        return []

    monkeypatch.setattr(importlib.metadata, "entry_points", fake_entry_points)
    reg = DriverRegistry()
    loaded = reg.load_entry_points()
    assert loaded == ["plugin-meter"]
    assert reg.get("plugin-meter") is not None


def test_registry_tcp_ipv6_and_options_roundtrip_and_duplicate_rejection(tmp_path):
    """L3 & L4: TCP/IPv6 addresses round-trip cleanly and nested JSON options remain hashable."""
    path = tmp_path / "instruments.json"
    cfg = registry.add_instrument(
        "siglent-spd3303x",
        address="tcp://[::1]:5025",
        options={"timeout_ms": 2500, "tags": ["bench", "main"]},
        path=path,
    )
    assert cfg.id == "siglent-spd3303x"
    assert cfg.port is None
    assert cfg.address == "tcp://[::1]:5025"
    assert cfg.options_dict == {"timeout_ms": 2500, "tags": ["bench", "main"]}
    assert isinstance(hash(cfg), int)  # nested list options froze cleanly

    loaded = registry.load_instruments(path)
    assert loaded == [HANTEK, cfg]

    with pytest.raises(ValueError, match="already"):
        registry.add_instrument("siglent-spd3303x", address="tcp://[::1]:5025", path=path)

    cfg2 = registry.add_instrument("siglent-spd3303x", address="tcp://192.168.1.51:5025", path=path)
    assert cfg2.id == "siglent-spd3303x-2"

    registry.remove_instrument(cfg.id, path=path)
    assert [c.id for c in registry.load_instruments(path)] == [HANTEK.id, "siglent-spd3303x-2"]


def test_service_scpi_ops_gating_and_remote_scpi_transport(tmp_path, monkeypatch):
    """H6 & M12: Service SCPI ops reject non-SCPI slots and power RemoteScpiTransport cleanly."""
    from metrideck.fake import FakeTransport
    from metrideck.service.client import RemoteScpiTransport
    from metrideck.service.protocol import recv_msg, send_msg
    from metrideck.service.server import ScopeService
    from service.conftest import raw_client

    def scpi_call(sock, header):
        send_msg(sock, header, b"")
        while True:
            reply, data = recv_msg(sock)
            if "ok" not in reply:
                continue
            return reply, data

    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path))
    scpi_cfg = InstrumentConfig("dmm1", "siglent-sdm3045x", port=None, address="tcp://127.0.0.1:5025")
    fluke_cfg = InstrumentConfig("fluke123", "fluke123", port="COM6")
    fake_scpi = FakeScpiTransport(
        lambda cmd: b"#13\xAA\xBB\xCC" if cmd == "BIN?" else (
            "Siglent Technologies,SDM3045X,SN1,1.0" if cmd == "*IDN?" else None
        ),
    )

    def open_link(config: InstrumentConfig):
        if config.id == "dmm1":
            return fake_scpi
        raise RuntimeError("unexpected open")

    hantek = FakeTransport()
    svc = ScopeService(
        lambda res, ms: hantek,
        idle_s=60,
        instruments=[HANTEK, scpi_cfg, fluke_cfg],
        open_fluke_link=open_link,
    )
    endpoint = svc.start()
    try:
        # 1. RemoteScpiTransport round-trips through the service slot broker (H6)
        rtr = RemoteScpiTransport.connect(endpoint, "dmm1", share=True, timeout_ms=2000)
        try:
            with rtr.hold():
                assert rtr.query("*IDN?") == "Siglent Technologies,SDM3045X,SN1,1.0"
                rtr.write("CONFigure:VOLTage:DC")
                assert rtr.query_binary("BIN?") == b"\xAA\xBB\xCC"
            assert "CONFigure:VOLTage:DC" in fake_scpi.commands
        finally:
            rtr.close()

        # 2. M12: Fluke slot must reject scpi_query cleanly
        fsock = raw_client(endpoint, kind="client", share=False, protocol=2, instrument="fluke123", name="bad-op")
        try:
            r_bad, _ = scpi_call(fsock, {"op": "scpi_query", "cmd": "*IDN?"})
            assert r_bad["ok"] is False
            assert "SCPI profile/plugin" in r_bad.get("message", "")
        finally:
            fsock.close()
    finally:
        svc.stop()


def test_visa_profile_opens_through_instrument_slot(monkeypatch):
    """M1: A VISA-connection YAML profile opens inside InstrumentSlot with identity & lost attributes."""
    from metrideck.drivers.loader import registration_from_profile
    from metrideck.drivers.scpi_profile import parse_profile_dict

    class _FakeVisaInst:
        resource_name = "USB0::0x1234::0x5678::SN1::INSTR"
        timeout = 3000
        read_termination = None
        write_termination = None

        def write(self, cmd: str) -> None:
            pass

        def read_raw(self) -> bytes:
            return b"ACME,VISA-DMM,SN1,1.0\n"

        def close(self) -> None:
            pass

    class _FakeRM:
        def __init__(self, backend: str = "") -> None:
            pass

        def open_resource(self, res: str):
            return _FakeVisaInst()

    class _FakePyVisa:
        ResourceManager = _FakeRM

    import metrideck.transport as tr_mod

    monkeypatch.setattr(tr_mod, "_prepare_libusb", lambda: None)
    monkeypatch.setitem(sys.modules, "pyvisa", _FakePyVisa)

    prof = parse_profile_dict(
        {
            "id": "acme-visa-dmm",
            "display_name": "ACME VISA DMM",
            "archetype": "scalar_meter",
            "connection": "visa",
            "idn_match": "ACME.*VISA-DMM",
            "readings": ["primary"],
            "commands": {"read_primary": {"query": "READ?", "unit": "V"}},
        }
    )
    reg = registration_from_profile(prof)
    cfg = InstrumentConfig("acme1", "acme-visa-dmm", port=None, address="USB0::0x1234::0x5678::SN1::INSTR")
    link = reg.open_link(cfg)
    try:
        assert link.identity == "ACME,VISA-DMM,SN1,1.0"
        assert link.lost is False
    finally:
        link.close()


def test_an_io_board_is_loaded_beside_the_scpi_profiles(tmp_path, caplog):
    from auxio import rig

    (tmp_path / "a.yaml").write_text(rig.TEXT, "utf-8")
    (tmp_path / "b.yaml").write_text(rig.TEXT.replace("safe: 100", "safe: 200"), "utf-8")      # refused, not fatal
    registry = DriverRegistry()
    registry._loaded = True
    assert [p.id for p in registry.load_profile_dir(tmp_path)] == ["bench-fixture"]
    reg = registry.get("bench-fixture")
    assert reg.io.outputs["fan"].safe == 100.0 and reg.profile is None and registry.profiles() == {}
    assert (reg.model.connection, reg.model.capabilities, reg.model.actions) == (
        "serial", frozenset({"aux_io"}), frozenset({"io"}))
    assert "b.yaml" in caplog.text and "0 to 100" in caplog.text


def test_drivers_list_names_an_io_board(tmp_path, monkeypatch):
    import json

    from click.testing import CliRunner

    from auxio import rig
    from metrideck.cli import main
    from metrideck.drivers.loader import REGISTRY

    (tmp_path / "a.yaml").write_text(rig.TEXT, "utf-8")
    monkeypatch.setenv("METRIDECK_PROFILES_DIR", str(tmp_path))
    REGISTRY.reload()
    try:
        out = CliRunner().invoke(main, ["--json", "drivers", "list"]).output
    finally:
        monkeypatch.delenv("METRIDECK_PROFILES_DIR")
        REGISTRY.reload()
    row = next(r for r in json.loads(out) if r["id"] == "bench-fixture")
    assert (row["archetype"], row["connection"], row["status"]) == ("io", "serial", "described by its file")
