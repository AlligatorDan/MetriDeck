"""Tests for tools/map_fluke_setup.py against simulated meters through the in-process fake service."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from freescope.fake import FakeTransport
from freescope.instruments.fluke.codec import edit_setup, parse_setup
from freescope.instruments.fluke.link import SerialLink
from freescope.instruments.fluke.profiles import PROFILE_123, PROFILE_199C
from freescope.instruments.fluke.scopemeter import FlukeScopeMeter, RecordingWouldStop
from freescope.instruments.fluke.sim123 import FakeFluke123Port
from freescope.instruments.fluke.sim199c import FakeFluke199CPort
from freescope.instruments.registry import add_instrument, load_instruments
from freescope.service import launch
from freescope.service.server import ScopeService, service_dir

from service.test_slots import no_link_pauses  # noqa: F401 - autouse fixture

TOOL_PATH = Path(__file__).resolve().parents[2] / "tools" / "map_fluke_setup.py"


def _load_tool():
    spec = importlib.util.spec_from_file_location("map_fluke_setup", TOOL_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["map_fluke_setup"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def no_real_service(monkeypatch):
    def start_service(*args, **kwargs):
        raise AssertionError("a test tried to start a real scope service process")

    monkeypatch.setattr(launch, "start_service", start_service)


class Recording199CPort(FakeFluke199CPort):
    """FakeFluke199CPort that records commands and received PS blocks."""

    def __init__(self, *, mode: str = "scope") -> None:
        super().__init__(mode=mode)
        self.commands: list[str] = []
        self.ps_blocks: list[bytes] = []

    def _command(self, line: str) -> None:
        self.commands.append(line)
        super()._command(line)

    def _receive_block(self, data: bytes) -> None:
        before_len = len(self.ps_blocks)
        prev_block = bytes(self._block) + data
        try:
            parse_setup(prev_block)
            complete = True
        except Exception:
            complete = False
        super()._receive_block(data)
        if complete and len(self.ps_blocks) == before_len:
            self.ps_blocks.append(prev_block)


def _start_service_for_199c(mode: str = "scope"):
    add_instrument("fluke199c", "COM6", id="fluke199c")
    port = Recording199CPort(mode=mode)

    def open_link(config):
        link = SerialLink(config.port or port.port, profile=PROFILE_199C, open_port=lambda *a, **kw: port)
        link.open()
        return link

    svc = ScopeService(
        lambda resource, ms: FakeTransport(),
        idle_s=None,
        endpoint_dir=service_dir(),
        instruments=load_instruments(),
        open_fluke_link=open_link,
    )
    svc.start()
    return svc, port


def test_diff_nodes_ignores_given_ids():
    mod = _load_tool()
    port = FakeFluke123Port(mode="scope")
    before = port.setup
    after = edit_setup(before, {17: b"\x00\x01\x00\x00\x00\x00", 14: b"\x07\x00"})

    diffs = mod.diff_nodes(before, after, ignore={17, 27})
    assert list(diffs.keys()) == [14]
    before_14, after_14 = diffs[14]
    assert after_14 == b"\x07\x00"
    assert before_14 != after_14


def test_watch_saves_only_changed_blocks(tmp_path: Path):
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_watch")
        try:
            orig_nodes = {n.id: n.data for n in parse_setup(port.setup)}
            node_id = next(nid for nid in orig_nodes if nid not in (130, 140) and len(orig_nodes[nid]) >= 1)
            new_val = bytes([(orig_nodes[node_id][0] ^ 0x01)]) + orig_nodes[node_id][1:]

            polls = 0

            def fake_sleep(_seconds: float) -> None:
                nonlocal polls
                polls += 1
                if polls == 1:
                    port.setup = edit_setup(port.setup, {node_id: new_val})
                elif polls >= 2:
                    raise KeyboardInterrupt

            out = tmp_path / "watch_out"
            mod.watch(meter, out, period_s=0.01, label=lambda: "toggled_node", sleep=fake_sleep)

            bins = sorted(out.glob("*.bin"))
            assert len(bins) == 2
            jsonl_lines = (out / "watch.jsonl").read_text(encoding="utf-8").strip().splitlines()
            assert len(jsonl_lines) == 1
            entry = json.loads(jsonl_lines[0])
            assert entry["label"] == "toggled_node"
            assert str(node_id) in entry["changed"] or node_id in entry["changed"]

            # Never sends anything but QS and IS (plus ID/PC from initial link open)
            watch_cmds = [c.split(" ", 1)[0] for c in port.commands if c.split(" ", 1)[0] not in ("ID", "PC", "CV")]
            assert set(watch_cmds) <= {"QS", "IS"}
        finally:
            meter.close()
    finally:
        svc.stop()


def test_write_and_check_records_value_backup_readback_screenshot(tmp_path: Path):
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_write")
        try:
            orig_nodes = {n.id: n.data for n in parse_setup(port.setup)}
            node_id = 14
            v1 = bytes([(orig_nodes[node_id][0] ^ 0x01)]) + orig_nodes[node_id][1:]
            v2 = bytes([(orig_nodes[node_id][0] ^ 0x02)]) + orig_nodes[node_id][1:]

            out = tmp_path / "write_out"
            lines = mod.write_and_check(
                meter,
                out,
                node_id,
                [("step1", v1), ("step2", v2)],
                ignore=set(),
                screenshot=True,
            )
            assert len(lines) == 2
            assert all("surprise" not in line for line in lines)
            assert len(list(out.glob("*.fluke-setup.json"))) == 2
            assert len(list(out.glob("*_readback.bin"))) == 2
            assert len(list(out.glob("*.png"))) == 2

            jsonl = (out / "write.jsonl").read_text(encoding="utf-8").strip().splitlines()
            assert len(jsonl) == 2
        finally:
            meter.close()
    finally:
        svc.stop()


def test_write_and_check_stops_and_restores_on_readback_mismatch(tmp_path: Path):
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_mismatch")
        try:
            orig_setup = port.setup
            orig_nodes = {n.id: n.data for n in parse_setup(orig_setup)}
            node_id = 14
            other_node = next(nid for nid in orig_nodes if nid not in (node_id, 130, 140) and len(orig_nodes[nid]) >= 2)
            port._PS_BUMP_NODES = (other_node,)

            v1 = bytes([(orig_nodes[node_id][0] ^ 0x01)]) + orig_nodes[node_id][1:]
            v2 = bytes([(orig_nodes[node_id][0] ^ 0x02)]) + orig_nodes[node_id][1:]

            out = tmp_path / "mismatch_out"
            lines = mod.write_and_check(
                meter,
                out,
                node_id,
                [("first", v1), ("second", v2)],
                ignore=set(),
                screenshot=False,
            )
            assert len(lines) == 1
            assert "surprise" in lines[0]
            assert port.ps_blocks[-1] == orig_setup
            jsonl_text = (out / "write.jsonl").read_text(encoding="utf-8")
            assert "surprise" in jsonl_text
        finally:
            meter.close()
    finally:
        svc.stop()


def test_write_mode_requires_yes_write(tmp_path: Path):
    mod = _load_tool()
    with pytest.raises(SystemExit) as exc:
        mod.main([
            "write",
            "--instrument", "fluke199c",
            "--out", str(tmp_path / "out"),
            "--node", "14",
            "--value", "v1=0100",
        ])
    assert exc.value.code == 2


def test_write_and_check_refuses_forbidden_node(tmp_path: Path):
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_forbid")
        try:
            with pytest.raises(ValueError, match="forbidden"):
                mod.write_and_check(
                    meter,
                    tmp_path / "forbid_out",
                    130,
                    [("bad", b"\x00")],
                    ignore=set(),
                    screenshot=False,
                )
            assert port.ps_blocks == []
        finally:
            meter.close()
    finally:
        svc.stop()


def test_write_and_check_refuses_199c_while_recording(tmp_path: Path):
    mod = _load_tool()
    svc, port = _start_service_for_199c("trend")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_trend")
        try:
            with pytest.raises(RecordingWouldStop):
                mod.write_and_check(
                    meter,
                    tmp_path / "trend_out",
                    14,
                    [("v1", b"\x01\x00")],
                    ignore=set(),
                    screenshot=False,
                )
            assert port.ps_blocks == []
        finally:
            meter.close()
    finally:
        svc.stop()


def test_cli_write_via_service(tmp_path: Path):
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        orig_nodes = {n.id: n.data for n in parse_setup(port.setup)}
        new_hex = (bytes([(orig_nodes[14][0] ^ 0x01)]) + orig_nodes[14][1:]).hex()
        out = tmp_path / "cli_out"
        rc = mod.main([
            "write",
            "--instrument", "fluke199c",
            "--out", str(out),
            "--node", "14",
            "--value", f"step1={new_hex}",
            "--no-screenshot",
            "--yes-write",
        ])
        assert rc == 0
        assert len(list(out.glob("*.fluke-setup.json"))) == 1
        assert len(list(out.glob("*_readback.bin"))) == 1
    finally:
        svc.stop()


def test_cli_forbids_default_nodes(tmp_path: Path):
    mod = _load_tool()
    with pytest.raises(SystemExit) as exc:
        mod.main([
            "write",
            "--instrument", "fluke199c",
            "--out", str(tmp_path / "out"),
            "--node", "130",
            "--value", "v1=01",
            "--yes-write",
        ])
    assert exc.value.code == 2
