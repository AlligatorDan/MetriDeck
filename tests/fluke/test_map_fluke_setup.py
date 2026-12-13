"""Tests for tools/map_fluke_setup.py against simulated meters through the in-process fake service."""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

from metrideck.errors import DsoError
from metrideck.fake import FakeTransport
from metrideck.instruments.fluke.codec import edit_setup, parse_setup
from metrideck.instruments.fluke.f123 import Fluke123
from metrideck.instruments.fluke.link import SerialLink
from metrideck.instruments.fluke.profiles import PROFILE_123, PROFILE_199C
from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter, RecordingWouldStop
from metrideck.instruments.fluke.sim123 import FakeFluke123Port, _Rejected
from metrideck.instruments.fluke.sim199c import FakeFluke199CPort
from metrideck.instruments.registry import add_instrument, load_instruments
from metrideck.service import launch
from metrideck.service.server import ScopeService, service_dir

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


def _start_service_for_123(mode: str = "scope"):
    add_instrument("fluke123", "COM7", id="fluke123")
    port = FakeFluke123Port(mode=mode)

    def open_link(config):
        link = SerialLink(config.port or port.port, profile=PROFILE_123, open_port=lambda *a, **kw: port)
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


def test_write_and_check_recovers_when_readback_fails_after_ps(tmp_path: Path, monkeypatch):
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_c1_readback")
        try:
            orig_setup = port.setup
            orig_nodes = {n.id: n.data for n in parse_setup(orig_setup)}
            node_id = 14
            v1 = bytes([(orig_nodes[node_id][0] ^ 0x01)]) + orig_nodes[node_id][1:]
            v2 = bytes([(orig_nodes[node_id][0] ^ 0x02)]) + orig_nodes[node_id][1:]

            real_setup = meter.setup
            calls = 0

            def failing_readback(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise DsoError("meter stopped answering QS")
                return real_setup(*args, **kwargs)

            monkeypatch.setattr(meter, "setup", failing_readback)

            out = tmp_path / "c1_readback"
            lines = mod.write_and_check(
                meter, out, node_id, [("first", v1), ("second", v2)], ignore=set(), screenshot=False
            )
            assert len(lines) == 1
            assert "surprise" in lines[0]
            assert lines[0]["restored"] is True
            assert lines[0]["backup"]
            assert port.ps_blocks[-1] == orig_setup
            jsonl = [json.loads(line) for line in (out / "write.jsonl").read_text(encoding="utf-8").splitlines()]
            assert len(jsonl) == 1
            assert "surprise" in jsonl[0]
            assert jsonl[0]["backup"] == lines[0]["backup"]
        finally:
            meter.close()
    finally:
        svc.stop()


def test_write_and_check_recovers_when_screenshot_fails_after_ps(tmp_path: Path, monkeypatch):
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_c1_qp")
        try:
            orig_setup = port.setup
            orig_nodes = {n.id: n.data for n in parse_setup(orig_setup)}
            node_id = 14
            v1 = bytes([(orig_nodes[node_id][0] ^ 0x01)]) + orig_nodes[node_id][1:]
            v2 = bytes([(orig_nodes[node_id][0] ^ 0x02)]) + orig_nodes[node_id][1:]

            def failing_qp(*args, **kwargs):
                raise DsoError("QP timed out")

            monkeypatch.setattr(meter, "save_screenshot", failing_qp)

            out = tmp_path / "c1_qp"
            lines = mod.write_and_check(
                meter, out, node_id, [("first", v1), ("second", v2)], ignore=set(), screenshot=True
            )
            assert len(lines) == 1
            assert "surprise" in lines[0]
            assert lines[0]["restored"] is True
            assert port.ps_blocks[-1] == orig_setup
        finally:
            meter.close()
    finally:
        svc.stop()


def test_write_and_check_records_both_failures_when_restore_ps_fails(tmp_path: Path, monkeypatch):
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_c1_restore_fail")
        try:
            orig_nodes = {n.id: n.data for n in parse_setup(port.setup)}
            node_id = 14
            v1 = bytes([(orig_nodes[node_id][0] ^ 0x01)]) + orig_nodes[node_id][1:]
            v2 = bytes([(orig_nodes[node_id][0] ^ 0x02)]) + orig_nodes[node_id][1:]

            real_setup = meter.setup
            qs_calls = 0

            def failing_readback(*args, **kwargs):
                nonlocal qs_calls
                qs_calls += 1
                if qs_calls >= 2:
                    raise DsoError("readback silent")
                return real_setup(*args, **kwargs)

            monkeypatch.setattr(meter, "setup", failing_readback)

            real_ps = meter._link.program_setup
            ps_calls = 0

            def fail_second_ps(block: bytes) -> None:
                nonlocal ps_calls
                ps_calls += 1
                if ps_calls >= 2:
                    raise DsoError("restore PS failed")
                return real_ps(block)

            monkeypatch.setattr(meter._link, "program_setup", fail_second_ps)

            out = tmp_path / "c1_restore_fail"
            lines = mod.write_and_check(
                meter, out, node_id, [("first", v1), ("second", v2)], ignore=set(), screenshot=False
            )
            assert len(lines) == 1
            assert "readback silent" in lines[0]["surprise"]
            assert lines[0]["restored"] is False
            assert "restore PS failed" in lines[0]["restore_outcome"]
            assert lines[0]["backup"]
            jsonl = [json.loads(line) for line in (out / "write.jsonl").read_text(encoding="utf-8").splitlines()]
            assert len(jsonl) == 1
            assert "restore PS failed" in jsonl[0]["restore_outcome"]
            assert jsonl[0]["backup"] == lines[0]["backup"]
        finally:
            meter.close()
    finally:
        svc.stop()


def test_write_and_check_refuses_restore_ps_if_199c_recording_started(tmp_path: Path, monkeypatch):
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_c2_rec")
        try:
            orig_nodes = {n.id: n.data for n in parse_setup(port.setup)}
            node_id = 14
            v1 = bytes([(orig_nodes[node_id][0] ^ 0x01)]) + orig_nodes[node_id][1:]
            v2 = bytes([(orig_nodes[node_id][0] ^ 0x02)]) + orig_nodes[node_id][1:]

            real_ps = meter._link.program_setup

            def ps_then_start_recording(block: bytes) -> None:
                real_ps(block)
                port.recording = True

            monkeypatch.setattr(meter._link, "program_setup", ps_then_start_recording)

            out = tmp_path / "c2_rec"
            lines = mod.write_and_check(
                meter, out, node_id, [("first", v1), ("second", v2)], ignore=set(), screenshot=False
            )
            assert len(lines) == 1
            assert len(port.ps_blocks) == 1  # only the edited PS, no restore PS sent
            assert lines[0]["restored"] is False
            assert "restore blocked: recording" in lines[0]["restore_outcome"]
            assert lines[0]["backup"]
        finally:
            meter.close()
    finally:
        svc.stop()


def test_write_and_check_holds_meter_per_value(tmp_path: Path, monkeypatch):
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_i1_hold")
        try:
            orig_nodes = {n.id: n.data for n in parse_setup(port.setup)}
            node_id = 14
            v1 = bytes([(orig_nodes[node_id][0] ^ 0x01)]) + orig_nodes[node_id][1:]
            v2 = bytes([(orig_nodes[node_id][0] ^ 0x02)]) + orig_nodes[node_id][1:]

            outer_events: list[str] = []
            depth = 0
            real_hold = meter.hold

            from contextlib import contextmanager

            @contextmanager
            def spy_hold(wait_s=None):
                nonlocal depth
                if depth == 0:
                    outer_events.append("enter")
                depth += 1
                try:
                    with real_hold(wait_s):
                        yield
                finally:
                    depth -= 1
                    if depth == 0:
                        outer_events.append("exit")

            monkeypatch.setattr(meter, "hold", spy_hold)

            real_ps = meter._link.program_setup

            def check_held_ps(block: bytes) -> None:
                assert depth >= 1, "PS must run inside meter.hold()"
                return real_ps(block)

            monkeypatch.setattr(meter._link, "program_setup", check_held_ps)

            out = tmp_path / "i1_hold"
            lines = mod.write_and_check(
                meter, out, node_id, [("v1", v1), ("v2", v2)], ignore=set(), screenshot=False
            )
            assert len(lines) == 2
            assert outer_events == ["enter", "exit", "enter", "exit"]
        finally:
            meter.close()
    finally:
        svc.stop()


def test_watch_command_stream_is_strictly_readonly_including_refused_qs(tmp_path: Path, monkeypatch):
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_i2_watch")
        try:
            orig_nodes = {n.id: n.data for n in parse_setup(port.setup)}
            node_id = next(nid for nid in orig_nodes if nid not in (130, 140) and len(orig_nodes[nid]) >= 1)
            new_val = bytes([(orig_nodes[node_id][0] ^ 0x01)]) + orig_nodes[node_id][1:]

            real_execute = port._execute
            qs_count = 0
            refused_qs_idx: int | None = None

            def refuse_second_qs(name: str, argument: str) -> bytes:
                nonlocal qs_count, refused_qs_idx
                if name == "QS":
                    qs_count += 1
                    if qs_count == 2:
                        refused_qs_idx = len(port.commands) - 1
                        raise _Rejected(1, 0)
                return real_execute(name, argument)

            monkeypatch.setattr(port, "_execute", refuse_second_qs)

            polls = 0

            def fake_sleep(_seconds: float) -> None:
                nonlocal polls
                polls += 1
                if polls == 2:
                    port.setup = edit_setup(port.setup, {node_id: new_val})
                elif polls >= 3:
                    raise KeyboardInterrupt

            out = tmp_path / "i2_watch"
            meter._check_not_recording("QS")
            before_watch = len(port.commands)
            mod.watch(meter, out, period_s=0.01, label=lambda: "after_refusal", sleep=fake_sleep)
            after_watch = len(port.commands)
            assert len(list(out.glob("*.bin"))) == 2
        finally:
            meter.close()
    finally:
        svc.stop()

    assert refused_qs_idx is not None
    connect_cmds = port.commands[:before_watch]
    watch_cmds = port.commands[before_watch:after_watch]
    close_cmds = port.commands[after_watch:]

    for cmd in connect_cmds + close_cmds:
        allowed = (
            cmd in {"ID", "CV", "IS"}
            or re.fullmatch(r"PC \d+", cmd) is not None
        )
        assert allowed, f"disallowed command in connect/close phase: {cmd!r}"

    assert sum(1 for c in watch_cmds if c == "QS") >= 3
    for cmd in watch_cmds:
        assert re.fullmatch(r"PC \d+", cmd) is None, f"PC not allowed during watch(): {cmd!r}"
        assert cmd in {"QS", "QS 0", "IS", "ST"}, f"disallowed command during watch(): {cmd!r}"

    st_indices = [i for i, cmd in enumerate(watch_cmds) if cmd == "ST"]
    assert len(st_indices) == 1, f"expected exactly one ST during watch(), got {st_indices}"
    assert before_watch <= refused_qs_idx < after_watch
    assert st_indices[0] == (refused_qs_idx - before_watch) + 1, (
        f"ST must immediately follow refused QS at {refused_qs_idx - before_watch}, got {st_indices[0]}"
    )


def test_write_and_check_123_always_ignores_17_and_27(tmp_path: Path):
    mod = _load_tool()
    svc, port = _start_service_for_123("scope")
    try:
        meter = Fluke123.connect("fluke123", name="test_i3_123")
        try:
            orig_nodes = {n.id: n.data for n in parse_setup(port.setup)}
            node_id = 14
            v1 = bytes([(orig_nodes[node_id][0] ^ 0x01)]) + orig_nodes[node_id][1:]

            out = tmp_path / "i3_123"
            lines = mod.write_and_check(
                meter, out, node_id, [("step1", v1)], ignore=set(), screenshot=False
            )
            assert len(lines) == 1
            assert "surprise" not in lines[0]
        finally:
            meter.close()
    finally:
        svc.stop()


def test_reusing_output_dir_preserves_all_files_and_links_jsonl(tmp_path: Path):
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_i4_reuse")
        try:
            orig_nodes = {n.id: n.data for n in parse_setup(port.setup)}
            node_id = 14
            v1 = bytes([(orig_nodes[node_id][0] ^ 0x01)]) + orig_nodes[node_id][1:]
            v2 = bytes([(orig_nodes[node_id][0] ^ 0x02)]) + orig_nodes[node_id][1:]

            out = tmp_path / "reuse_write"
            mod.write_and_check(meter, out, node_id, [("same", v1)], ignore=set(), screenshot=True)
            mod.write_and_check(meter, out, node_id, [("same", v2)], ignore=set(), screenshot=True)

            assert len(list(out.glob("*.fluke-setup.json"))) == 2
            assert len(list(out.glob("*_readback.bin"))) == 2
            assert len(list(out.glob("*.png"))) == 2
            jsonl = [json.loads(line) for line in (out / "write.jsonl").read_text(encoding="utf-8").splitlines()]
            assert len(jsonl) == 2
            assert jsonl[0]["backup"] != jsonl[1]["backup"]
            assert jsonl[0]["readback"] != jsonl[1]["readback"]
            assert jsonl[0]["screenshot"] != jsonl[1]["screenshot"]
            for row in jsonl:
                assert (out / row["backup"]).is_file()
                assert (out / row["readback"]).is_file()
                assert (out / row["screenshot"]).is_file()

            watch_out = tmp_path / "reuse_watch"
            for run_idx in range(2):
                polls = 0

                def fake_sleep(_seconds: float, _run=run_idx) -> None:
                    nonlocal polls
                    polls += 1
                    if polls == 1:
                        val = bytes([(orig_nodes[node_id][0] ^ (0x10 + _run))]) + orig_nodes[node_id][1:]
                        port.setup = edit_setup(port.setup, {node_id: val})
                    elif polls >= 2:
                        raise KeyboardInterrupt

                mod.watch(meter, watch_out, period_s=0.01, label=lambda: "same", sleep=fake_sleep)

            assert len(list(watch_out.glob("*_baseline.bin"))) == 2
            assert len(list(watch_out.glob("*_same.bin"))) == 2
            watch_jsonl = [json.loads(line) for line in (watch_out / "watch.jsonl").read_text(encoding="utf-8").splitlines()]
            assert len(watch_jsonl) == 2
            assert watch_jsonl[0]["file"] != watch_jsonl[1]["file"]
            assert all((watch_out / row["file"]).is_file() for row in watch_jsonl)
        finally:
            meter.close()
    finally:
        svc.stop()


def test_cli_invalid_ignore_and_forbid_exit_2_without_connecting(tmp_path: Path, monkeypatch):
    mod = _load_tool()

    def fail_open(**kwargs):
        raise AssertionError("_open_meter should not be called on invalid args")

    monkeypatch.setattr(mod, "_open_meter", fail_open)

    with pytest.raises(SystemExit) as exc1:
        mod.main(["watch", "--instrument", "fluke199c", "--out", str(tmp_path), "--ignore", "14,bad"])
    assert exc1.value.code == 2

    with pytest.raises(SystemExit) as exc2:
        mod.main([
            "write", "--instrument", "fluke199c", "--out", str(tmp_path),
            "--node", "14", "--value", "v1=01", "--forbid", "130,bad", "--yes-write",
        ])
    assert exc2.value.code == 2


@pytest.mark.parametrize("stage", ["ps", "qs", "qp"])
def test_write_and_check_recovers_and_reraises_on_keyboard_interrupt(
    tmp_path: Path, monkeypatch, stage: str
):
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name=f"test_c1_ki_{stage}")
        try:
            orig_setup = port.setup
            orig_nodes = {n.id: n.data for n in parse_setup(orig_setup)}
            node_id = 14
            v1 = bytes([(orig_nodes[node_id][0] ^ 0x01)]) + orig_nodes[node_id][1:]
            v2 = bytes([(orig_nodes[node_id][0] ^ 0x02)]) + orig_nodes[node_id][1:]

            if stage == "ps":
                real_ps = meter._link.program_setup
                ps_calls = 0

                def ki_on_first_ps(block: bytes) -> None:
                    nonlocal ps_calls
                    ps_calls += 1
                    if ps_calls == 1:
                        raise KeyboardInterrupt
                    return real_ps(block)

                monkeypatch.setattr(meter._link, "program_setup", ki_on_first_ps)
            elif stage == "qs":
                real_setup = meter.setup
                qs_calls = 0

                def ki_on_readback(*args, **kwargs):
                    nonlocal qs_calls
                    qs_calls += 1
                    if qs_calls == 2:
                        raise KeyboardInterrupt
                    return real_setup(*args, **kwargs)

                monkeypatch.setattr(meter, "setup", ki_on_readback)
            else:
                def ki_on_qp(*args, **kwargs):
                    raise KeyboardInterrupt

                monkeypatch.setattr(meter, "save_screenshot", ki_on_qp)

            out = tmp_path / f"c1_ki_{stage}"
            with pytest.raises(KeyboardInterrupt):
                mod.write_and_check(
                    meter, out, node_id, [("first", v1), ("second", v2)], ignore=set(), screenshot=True
                )

            assert port.ps_blocks[-1] == orig_setup
            jsonl = [json.loads(line) for line in (out / "write.jsonl").read_text(encoding="utf-8").splitlines()]
            assert len(jsonl) == 1
            assert "surprise" in jsonl[0]
            assert jsonl[0]["restored"] is True
            assert (out / jsonl[0]["backup"]).is_file()
        finally:
            meter.close()
    finally:
        svc.stop()


def test_write_and_check_writes_journal_when_restore_interrupted(tmp_path: Path, monkeypatch):
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_c1_ki_restore")
        try:
            orig_nodes = {n.id: n.data for n in parse_setup(port.setup)}
            node_id = 14
            v1 = bytes([(orig_nodes[node_id][0] ^ 0x01)]) + orig_nodes[node_id][1:]

            real_setup = meter.setup
            qs_calls = 0

            def fail_readback(*args, **kwargs):
                nonlocal qs_calls
                qs_calls += 1
                if qs_calls >= 2:
                    raise DsoError("readback failed")
                return real_setup(*args, **kwargs)

            monkeypatch.setattr(meter, "setup", fail_readback)

            real_ps = meter._link.program_setup
            ps_calls = 0

            def ki_on_restore_ps(block: bytes) -> None:
                nonlocal ps_calls
                ps_calls += 1
                if ps_calls >= 2:
                    raise KeyboardInterrupt
                return real_ps(block)

            monkeypatch.setattr(meter._link, "program_setup", ki_on_restore_ps)

            out = tmp_path / "c1_ki_restore"
            with pytest.raises(KeyboardInterrupt):
                mod.write_and_check(
                    meter, out, node_id, [("first", v1)], ignore=set(), screenshot=False
                )

            jsonl = [json.loads(line) for line in (out / "write.jsonl").read_text(encoding="utf-8").splitlines()]
            assert len(jsonl) == 1
            assert "readback failed" in jsonl[0]["surprise"]
            assert jsonl[0]["restored"] is False
            assert jsonl[0]["restore_outcome"] == "restore interrupted"
            assert (out / jsonl[0]["backup"]).is_file()
        finally:
            meter.close()
    finally:
        svc.stop()


def test_write_and_check_restores_backup_when_success_journal_append_fails(tmp_path: Path, monkeypatch):
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_c1_journal_fail")
        try:
            orig_setup = port.setup
            orig_nodes = {n.id: n.data for n in parse_setup(orig_setup)}
            node_id = 14
            v1 = bytes([(orig_nodes[node_id][0] ^ 0x01)]) + orig_nodes[node_id][1:]

            def fail_journal(path: Path, entry: dict) -> None:
                raise OSError("disk full")

            monkeypatch.setattr(mod, "_append_jsonl", fail_journal)

            out = tmp_path / "c1_journal_fail"
            with pytest.raises(OSError, match="disk full"):
                mod.write_and_check(
                    meter, out, node_id, [("first", v1)], ignore=set(), screenshot=False
                )

            assert len(port.ps_blocks) == 2
            assert port.ps_blocks[-1] == orig_setup
        finally:
            meter.close()
    finally:
        svc.stop()


def test_concurrent_index_reservation_avoids_collision(tmp_path: Path, monkeypatch):
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_i4_collision")
        try:
            orig_nodes = {n.id: n.data for n in parse_setup(port.setup)}
            node_id = 14
            v1 = bytes([(orig_nodes[node_id][0] ^ 0x01)]) + orig_nodes[node_id][1:]

            out = tmp_path / "i4_write"
            out.mkdir()
            existing_backup = out / "01_step1_backup.fluke-setup.json"
            existing_backup.write_text("EXISTING_BACKUP", encoding="utf-8")
            existing_readback = out / "01_step1_readback.bin"
            existing_readback.write_bytes(b"EXISTING_READBACK")
            existing_png = out / "01_step1.png"
            existing_png.write_bytes(b"EXISTING_PNG")

            # Simulate another concurrent run having scanned the directory before 01_* existed.
            monkeypatch.setattr(mod, "_next_index", lambda _out: 1)

            lines = mod.write_and_check(
                meter, out, node_id, [("step1", v1)], ignore=set(), screenshot=True
            )
            assert len(lines) == 1
            assert existing_backup.read_text(encoding="utf-8") == "EXISTING_BACKUP"
            assert existing_readback.read_bytes() == b"EXISTING_READBACK"
            assert existing_png.read_bytes() == b"EXISTING_PNG"
            assert lines[0]["backup"] != existing_backup.name
            assert lines[0]["readback"] != existing_readback.name
            assert lines[0]["screenshot"] != existing_png.name
            assert (out / lines[0]["backup"]).is_file()
            assert (out / lines[0]["readback"]).is_file()
            assert (out / lines[0]["screenshot"]).is_file()

            watch_out = tmp_path / "i4_watch"
            watch_out.mkdir()
            existing_base = watch_out / "00_baseline.bin"
            existing_base.write_bytes(b"EXISTING_BASELINE")
            monkeypatch.setattr(mod, "_next_index", lambda _out: 0)

            def stop_immediately(_seconds: float) -> None:
                raise KeyboardInterrupt

            mod.watch(meter, watch_out, period_s=0.01, label=lambda: "x", sleep=stop_immediately)
            assert existing_base.read_bytes() == b"EXISTING_BASELINE"
            assert (watch_out / "01_baseline.bin").is_file()
        finally:
            meter.close()
    finally:
        svc.stop()


def test_write_and_check_restores_and_journals_if_cleanup_interrupted(tmp_path: Path, monkeypatch):
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_c1_cleanup_ki")
        try:
            orig_setup = port.setup
            orig_nodes = {n.id: n.data for n in parse_setup(orig_setup)}
            node_id = 14
            v1 = bytes([(orig_nodes[node_id][0] ^ 0x01)]) + orig_nodes[node_id][1:]
            wrong = bytes([(orig_nodes[node_id][0] ^ 0x02)]) + orig_nodes[node_id][1:]

            real_setup = meter.setup
            setup_calls = 0

            def mismatched_readback(*args, **kwargs):
                nonlocal setup_calls
                setup_calls += 1
                block = real_setup(*args, **kwargs)
                if setup_calls == 2:
                    return type(block)(raw=edit_setup(block.raw, {node_id: wrong}))
                return block

            monkeypatch.setattr(meter, "setup", mismatched_readback)

            def ki_on_cleanup(_path: Path | None) -> None:
                raise KeyboardInterrupt

            monkeypatch.setattr(mod, "_unlink_if_empty", ki_on_cleanup)

            out = tmp_path / "c1_cleanup_ki"
            with pytest.raises(KeyboardInterrupt):
                mod.write_and_check(
                    meter, out, node_id, [("first", v1)], ignore=set(), screenshot=False
                )

            assert port.ps_blocks[-1] == orig_setup
            jsonl = [json.loads(line) for line in (out / "write.jsonl").read_text(encoding="utf-8").splitlines()]
            assert len(jsonl) == 1
            assert "surprise" in jsonl[0]
            assert jsonl[0]["restored"] is True
            assert (out / jsonl[0]["backup"]).is_file()
        finally:
            meter.close()
    finally:
        svc.stop()


@pytest.mark.parametrize("exc_type", [BrokenPipeError, KeyboardInterrupt])
def test_write_and_check_success_print_failure_does_not_restore(
    tmp_path: Path, monkeypatch, exc_type: type[BaseException]
):
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_i5_print_fail")
        try:
            orig_nodes = {n.id: n.data for n in parse_setup(port.setup)}
            node_id = 14
            v1 = bytes([(orig_nodes[node_id][0] ^ 0x01)]) + orig_nodes[node_id][1:]

            def fail_print(*args, **kwargs):
                raise exc_type("stdout broken")

            monkeypatch.setattr("builtins.print", fail_print)

            out = tmp_path / "i5_print_fail"
            with pytest.raises(exc_type):
                mod.write_and_check(
                    meter, out, node_id, [("first", v1)], ignore=set(), screenshot=False
                )

            assert len(port.ps_blocks) == 1
            jsonl = [json.loads(line) for line in (out / "write.jsonl").read_text(encoding="utf-8").splitlines()]
            assert len(jsonl) == 1
            assert "surprise" not in jsonl[0]
        finally:
            meter.close()
    finally:
        svc.stop()


def test_write_and_check_success_list_append_failure_does_not_restore(
    tmp_path: Path, monkeypatch
):
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_i5_list_append_fail")
        try:
            orig_nodes = {n.id: n.data for n in parse_setup(port.setup)}
            node_id = 14
            v1 = bytes([(orig_nodes[node_id][0] ^ 0x01)]) + orig_nodes[node_id][1:]

            class RaisingList(list):
                def append(self, item):
                    raise RuntimeError("list append failed")

            monkeypatch.setattr(mod, "list", RaisingList, raising=False)

            out = tmp_path / "i5_list_append_fail"
            with pytest.raises(RuntimeError, match="list append failed"):
                mod.write_and_check(
                    meter, out, node_id, [("first", v1)], ignore=set(), screenshot=False
                )

            assert len(port.ps_blocks) == 1
            jsonl = [json.loads(line) for line in (out / "write.jsonl").read_text(encoding="utf-8").splitlines()]
            assert len(jsonl) == 1
            assert "surprise" not in jsonl[0]
        finally:
            meter.close()
    finally:
        svc.stop()


def _node_bytes(raw: bytes, node_id: int) -> bytes:
    return next(n.data for n in parse_setup(raw) if n.id == node_id)


def test_restore_reads_back_and_reports_ok():
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_restore_ok")
        try:
            orig_setup = port.setup
            orig_14 = _node_bytes(orig_setup, 14)
            port.setup = edit_setup(orig_setup, {14: bytes([orig_14[0] ^ 0x01]) + orig_14[1:]})
            sleeps: list[float] = []

            restored, outcome = mod._restore_backup(meter, orig_setup, set(), sleep=sleeps.append)
            assert restored is True
            assert outcome == "ok (read back)"
            assert sleeps == []
            assert port.setup == orig_setup
        finally:
            meter.close()
    finally:
        svc.stop()


def test_restore_read_back_mismatch_is_not_restored():
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_restore_mismatch")
        try:
            orig_setup = port.setup
            orig_nodes = {n.id: n.data for n in parse_setup(orig_setup)}
            other_node = next(nid for nid in orig_nodes if nid not in (130, 140) and len(orig_nodes[nid]) >= 2)
            port._PS_BUMP_NODES = (other_node,)
            sleeps: list[float] = []

            restored, outcome = mod._restore_backup(meter, orig_setup, set(), sleep=sleeps.append)
            assert restored is False
            assert len(port.ps_blocks) == 3
            assert sleeps == [1, 2]
            assert outcome == f"failed after 3 attempts: read-back differs on nodes {other_node}"
        finally:
            meter.close()
    finally:
        svc.stop()


def test_restore_retries_a_refused_ps_with_backoff():
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_restore_retry")
        try:
            orig_setup = port.setup
            orig_14 = _node_bytes(orig_setup, 14)
            port.setup = edit_setup(orig_setup, {14: bytes([orig_14[0] ^ 0x01]) + orig_14[1:]})

            real_command = port._command
            refuse_ps = True

            def refuse_first_ps(line: str) -> None:
                nonlocal refuse_ps
                if line == "PS" and refuse_ps:
                    refuse_ps = False
                    port.commands.append(line)
                    port._acknowledge(2)
                    return
                real_command(line)

            port._command = refuse_first_ps
            sleeps: list[float] = []

            restored, outcome = mod._restore_backup(meter, orig_setup, set(), sleep=sleeps.append)
            assert restored is True
            assert outcome == "ok (read back)"
            assert sleeps == [1]
            assert port.setup == orig_setup
        finally:
            meter.close()
    finally:
        svc.stop()


def test_restore_recovers_from_auto_with_recover_register():
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_restore_auto_rs")
        try:
            orig_setup = edit_setup(port.setup, {115: b"\x00"})
            port.stored[15] = orig_setup
            port.setup = edit_setup(orig_setup, {115: b"\x1f"})

            real_command = port._command

            def refuse_ps_in_auto(line: str) -> None:
                if line == "PS" and _node_bytes(port.setup, 115) != b"\x00":
                    port.commands.append(line)
                    port._acknowledge(2)
                    return
                real_command(line)

            port._command = refuse_ps_in_auto
            port.commands.clear()
            sleeps: list[float] = []

            restored, outcome = mod._restore_backup(
                meter, orig_setup, set(), recover_register=15, sleep=sleeps.append
            )
            assert restored is True
            assert outcome == "ok after RS 15 (read back)"
            assert sleeps == []
            rs_idx = port.commands.index("RS 15")
            at_idx = port.commands.index("AT")
            ps_idx = port.commands.index("PS")
            assert port.commands.count("RS 15") == 1
            assert port.commands.count("AT") == 1
            assert rs_idx < at_idx < ps_idx
        finally:
            meter.close()
    finally:
        svc.stop()


def test_restore_without_recover_register_never_sends_rs():
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_restore_auto_no_rs")
        try:
            orig_setup = edit_setup(port.setup, {115: b"\x00"})
            port.stored[15] = orig_setup
            port.setup = edit_setup(orig_setup, {115: b"\x1f"})

            real_command = port._command

            def refuse_ps_in_auto(line: str) -> None:
                if line == "PS" and _node_bytes(port.setup, 115) != b"\x00":
                    port.commands.append(line)
                    port._acknowledge(2)
                    return
                real_command(line)

            port._command = refuse_ps_in_auto
            port.commands.clear()
            sleeps: list[float] = []

            restored, outcome = mod._restore_backup(
                meter, orig_setup, set(), recover_register=None, sleep=sleeps.append
            )
            assert restored is False
            assert outcome.startswith("failed after 3 attempts:")
            assert sleeps == [1, 2]
            assert not any(cmd.startswith("RS") or cmd == "AT" for cmd in port.commands)
        finally:
            meter.close()
    finally:
        svc.stop()


@pytest.mark.parametrize("bad_reg", ["0", "16"])
def test_recover_register_option_is_validated(tmp_path: Path, bad_reg: str):
    mod = _load_tool()
    with pytest.raises(SystemExit) as exc:
        mod.main([
            "write",
            "--instrument", "fluke199c",
            "--out", str(tmp_path / "out"),
            "--node", "14",
            "--value", "v1=0100",
            "--yes-write",
            "--recover-register", bad_reg,
        ])
    assert exc.value.code == 2


def test_restore_stops_immediately_when_qs_detects_recording(monkeypatch):
    mod = _load_tool()
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_restore_qs_rec")
        try:
            orig_setup = port.setup
            orig_14 = _node_bytes(orig_setup, 14)
            port.setup = edit_setup(orig_setup, {14: bytes([orig_14[0] ^ 0x01]) + orig_14[1:]})

            real_ps = meter._link.program_setup

            def ps_then_start_recording(block: bytes) -> None:
                real_ps(block)
                port.recording = True

            monkeypatch.setattr(meter._link, "program_setup", ps_then_start_recording)
            sleeps: list[float] = []

            restored, outcome = mod._restore_backup(meter, orig_setup, set(), sleep=sleeps.append)
            assert restored is False
            assert outcome == "restore blocked: recording"
            assert sleeps == []
            assert len(port.ps_blocks) == 1
        finally:
            meter.close()
    finally:
        svc.stop()


def test_recover_register_is_refused_on_123_before_any_ps(tmp_path: Path):
    mod = _load_tool()
    svc, port = _start_service_for_123("scope")
    try:
        with pytest.raises(SystemExit) as exc:
            mod.main([
                "write",
                "--instrument", "fluke123",
                "--out", str(tmp_path / "cli_out"),
                "--node", "14",
                "--value", "v1=0100",
                "--yes-write",
                "--recover-register", "15",
            ])
        assert exc.value.code == 2
        assert "PS" not in port.log

        meter = Fluke123.connect("fluke123", name="test_123_no_recover_reg")
        try:
            with pytest.raises(ValueError, match="199C"):
                mod.write_and_check(
                    meter,
                    tmp_path / "api_out",
                    14,
                    [("v1", b"\x01\x00")],
                    ignore=set(),
                    screenshot=False,
                    recover_register=1,
                )
            assert "PS" not in port.log
        finally:
            meter.close()
    finally:
        svc.stop()
