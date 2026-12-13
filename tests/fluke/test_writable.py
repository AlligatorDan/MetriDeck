"""Writable settings model and FlukeScopeMeter.set_settings (Task 5)."""
from __future__ import annotations

import json
import socket
import threading
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pytest

from metrideck.errors import (
    DsoError,
    FlukeError,
    FlukeRejected,
    Preempted,
    ProtocolError,
    RecordingWouldStop,
    ScopeTimeout,
    ServiceGone,
)
from metrideck.instruments.fluke import Fluke123
from metrideck.instruments.fluke.codec import build_setup, edit_setup, parse_setup
from metrideck.instruments.fluke.link import SerialLink
from metrideck.instruments.fluke.profiles import PROFILE_199C
from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter
from metrideck.instruments.fluke.setup_map_123 import WRITABLE_123
from metrideck.instruments.fluke.setup_map_123 import decode_settings as decode_settings_123
from metrideck.instruments.fluke.setup_map_199c import (
    AUTO_BLOCKER_MESSAGE,
    WRITABLE_199C,
    decode_positions,
    decode_scales,
    decode_settings,
)
from metrideck.instruments.fluke.sim199c import FakeFluke199CPort
from metrideck.instruments.fluke.writable import SetReadbackError, SettingUnavailable, WritableSetting, choices, parse_value
from metrideck.fake import FakeTransport
from metrideck.instruments.registry import add_instrument, load_instruments
from metrideck.service.server import ScopeService, service_dir

FIXTURES = Path(__file__).parent / "fixtures" / "199c"
MANUAL_199C_RAW = bytes.fromhex(
    json.loads((FIXTURES / "01_Aprobe00_backup.fluke-setup.json").read_text(encoding="utf-8"))["raw_hex"]
)


@pytest.fixture(autouse=True)
def no_pacing(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda seconds: None)


def _start_service_for_199c(mode: str = "scope", raw_setup: bytes | None = None):
    add_instrument("fluke199c", "COM6", id="fluke199c")
    port = FakeFluke199CPort(mode=mode)
    if raw_setup is not None:
        port.setup = raw_setup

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


# ---- model unit tests --------------------------------------------------------------------------------------

def test_choices_scale_with_probe():
    a_range = WRITABLE_199C["A range"]
    c1 = choices(a_range, {"A probe": "1:1"})
    c10 = choices(a_range, {"A probe": "10:1"})
    assert c1[0] == "2 mV/div"
    assert c1[-1] == "100 V/div"
    assert c10[0] == "20 mV/div"
    assert c10[-1] == "1000 V/div"
    assert len(c1) == len(c10) == 15


def test_parse_value_accepts_short_forms():
    assert parse_value(WRITABLE_199C["Timebase"], "200us", {}) == "200 µs/div"
    assert parse_value(WRITABLE_199C["Timebase"], "5ns", {}) == "5 ns/div"
    assert parse_value(WRITABLE_199C["A range"], "2V", {"A probe": "1:1"}) == "2 V/div"
    assert parse_value(WRITABLE_199C["A range"], "1kV", {"A probe": "10:1"}) == "1000 V/div"
    assert parse_value(WRITABLE_199C["A probe"], "10", {}) == "10:1"
    assert parse_value(WRITABLE_199C["A position"], "0.5", {}) == "+0.50 div"
    assert parse_value(WRITABLE_199C["A position"], "-0.04 div", {}) == "-0.04 div"
    assert parse_value(WRITABLE_199C["A position"], "0", {}) == "0.00 div"


def test_parse_value_refuses_unverified():
    with pytest.raises(ValueError, match="5 ns/div"):
        parse_value(WRITABLE_199C["Timebase"], "2 ns/div", {})
    with pytest.raises(ValueError, match="2 mV/div"):
        parse_value(WRITABLE_199C["A range"], "1 mV/div", {"A probe": "1:1"})
    with pytest.raises(ValueError):
        parse_value(WRITABLE_199C["A position"], "0.05", {})
    with pytest.raises(ValueError):
        parse_value(WRITABLE_199C["A position"], "0.501", {})
    with pytest.raises(ValueError):
        parse_value(WRITABLE_199C["A position"], "0.04000000000000000000000000001", {})
    with pytest.raises(ValueError):
        parse_value(WRITABLE_199C["A position"], "5", {})


def test_each_199c_writable_encodes_what_it_decodes():
    # Use a manual 199C setup where Trigger source is A (not Ext) and Reading 1 is on A (not B)
    base = edit_setup(MANUAL_199C_RAW, {51: bytes.fromhex("8001030101"), 52: bytes.fromhex("0001030101")})
    base_nodes = {n.id: n.data for n in parse_setup(base)}
    for name, setting in WRITABLE_199C.items():
        current = decode_settings(base)
        for val in choices(setting, current):
            edits = setting.encode(val, base_nodes)
            edited_raw = edit_setup(base, edits)
            decoded = decode_settings(edited_raw)
            assert decoded[name] == val, f"{name}={val!r} decoded as {decoded[name]!r}"


def test_range_decode_applies_probe():
    # node 14 = 00 00 00 04 ff (0.4 -> 50 mV/div at 1:1, 500 mV/div at 10:1, 5 V/div at 100:1)
    raw_1 = edit_setup(MANUAL_199C_RAW, {11: b"\x02", 14: bytes.fromhex("00000004ff")})
    raw_10 = edit_setup(MANUAL_199C_RAW, {11: b"\x03", 14: bytes.fromhex("00000004ff")})
    raw_100 = edit_setup(MANUAL_199C_RAW, {11: b"\x04", 14: bytes.fromhex("00000004ff")})
    assert decode_settings(raw_1)["A range"] == "50 mV/div"
    assert decode_settings(raw_10)["A range"] == "500 mV/div"
    assert decode_settings(raw_100)["A range"] == "5 V/div"
    assert decode_scales(raw_1)[1] == pytest.approx(0.05)
    assert decode_scales(raw_10)[1] == pytest.approx(0.5)
    assert decode_scales(raw_100)[1] == pytest.approx(5.0)


def test_timebase_change_clamps_trigger_position():
    # 113 = -44 us (ff ff ff d4 fa), set Timebase to 2 us/div -> 113 clamped to -24 us (-12 div, ff ff ff e8 fa)
    raw = edit_setup(MANUAL_199C_RAW, {113: bytes.fromhex("ffffffd4fa")})
    nodes = {n.id: n.data for n in parse_setup(raw)}
    edits = WRITABLE_199C["Timebase"].encode("2 µs/div", nodes)
    assert edits[113] == bytes.fromhex("ffffffe8fa")
    decoded = decode_settings(edit_setup(raw, edits))
    assert decoded["Timebase"] == "2 µs/div"
    assert decoded["Trigger position"] == "-12.00 div"


def test_b_off_refused_while_a_reading_uses_b():
    raw = edit_setup(MANUAL_199C_RAW, {51: bytes.fromhex("8002030101")})
    nodes = {n.id: n.data for n in parse_setup(raw)}
    with pytest.raises(ValueError, match="Reading 1 uses input B"):
        WRITABLE_199C["B"].encode("off", nodes)


def test_trigger_level_refused_with_ext_source():
    raw = edit_setup(MANUAL_199C_RAW, {102: b"\x02"})
    nodes = {n.id: n.data for n in parse_setup(raw)}
    with pytest.raises(ValueError, match="Ext"):
        WRITABLE_199C["Trigger level"].encode("+1.00 div", nodes)


# ---- driver set_settings tests (via fake service) ---------------------------------------------------------

def test_probe_then_range_in_one_set(tmp_path):
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_probe_range")
        try:
            res = meter.set_settings({"A range": "5 V/div", "A probe": "100:1"}, backup_dir=tmp_path)
            assert res.settings["A probe"] == "100:1"
            assert res.settings["A range"] == "5 V/div"
        finally:
            meter.close()
    finally:
        svc.stop()


def test_set_writes_backup_then_edited_block_and_verifies(tmp_path):
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_set_ok")
        try:
            port.log.clear()
            res = meter.set_settings({"Timebase": "200us"}, backup_dir=tmp_path)
            assert res.settings["Timebase"] == "200 µs/div"
            assert res.backup is not None and res.backup.exists()
            backups = list(tmp_path.glob("*.fluke-setup.json"))
            assert len(backups) == 1
            assert port.log.count("PS") == 1
        finally:
            meter.close()
    finally:
        svc.stop()


def test_set_refuses_unverified_value_and_sends_nothing(tmp_path):
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_refuse_bad")
        try:
            port.log.clear()
            with pytest.raises(ValueError):
                meter.set_settings({"Timebase": "2 ns/div"}, backup_dir=tmp_path)
            assert "PS" not in port.log
            assert list(tmp_path.iterdir()) == []
        finally:
            meter.close()
    finally:
        svc.stop()


def test_set_refuses_empty_changes_before_any_traffic(tmp_path):
    """Fix round 1 I1: an empty `changes` dict is refused with a ValueError before any traffic - no hold,
    no setup read, no PS - so no caller can write the setup back unchanged by accident."""
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_empty_changes")
        try:
            port.log.clear()
            with pytest.raises(ValueError, match="at least one"):
                meter.set_settings({}, backup_dir=tmp_path)
            assert port.log == []                     # nothing was sent, not even a read
            assert list(tmp_path.iterdir()) == []     # and no backup was written
        finally:
            meter.close()
    finally:
        svc.stop()


def test_set_refused_while_auto(tmp_path):
    # qs_scope_200us.bin has node 115 != 00 (AUTO on)
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_auto")
        try:
            port.log.clear()
            with pytest.raises(FlukeError, match="Turn AUTO off on the meter"):
                meter.set_settings({"Timebase": "200us"}, backup_dir=tmp_path)
            assert "PS" not in port.log
            assert list(tmp_path.iterdir()) == []
        finally:
            meter.close()
    finally:
        svc.stop()


def test_set_refused_while_recording(tmp_path):
    svc, port = _start_service_for_199c("trend", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_rec")
        try:
            with pytest.raises(RecordingWouldStop):
                meter.set_settings({"Timebase": "200us"}, backup_dir=tmp_path)
            assert "QS" not in port.log
            assert "PS" not in port.log
            assert port.log[-1] == "IS"
        finally:
            meter.close()
    finally:
        svc.stop()


def test_set_readback_mismatch_reports_setting(tmp_path):
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_mismatch")
        try:
            orig_receive = port._receive_block

            def drop_edit(data):
                orig_receive(data)
                if port._block is None:
                    port.setup = MANUAL_199C_RAW

            port._receive_block = drop_edit
            with pytest.raises(SetReadbackError) as exc_info:
                meter.set_settings({"Timebase": "200us"}, backup_dir=tmp_path)
            err = exc_info.value
            assert err.setting == "Timebase"
            assert err.node == 111
            assert err.backup is not None and err.backup.exists()
            assert "Timebase" in str(err)
            assert "111" in str(err)
            assert str(err.backup) in str(err)
            # Finding 6: the error carries what was asked for and what the meter actually read back,
            # decoded, so the GUI can flash the affected field without reading the meter again.
            assert err.wanted == "200 µs/div"
            assert err.readback == "50 µs/div"         # the manual setup's own timebase, decoded
            assert "asked for 200 µs/div" in str(err)
            assert "meter has 50 µs/div" in str(err)
        finally:
            meter.close()
    finally:
        svc.stop()


@pytest.mark.parametrize(("ack", "attempts"), [(1, 1), (2, 2)])
def test_set_terminal_ps_refusal_names_ack_and_backup(tmp_path, ack, attempts):
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_ps_refusal")
        try:
            port.log.clear()
            orig_receive = port._receive_block

            def reject_ps(data):
                orig_receive(data)
                if port._block is None:
                    if ack == 2:
                        port.setup = MANUAL_199C_RAW  # Allow the single retry.
                    port._output = port._output[:-2] + f"{ack}\r".encode("ascii")

            port._receive_block = reject_ps
            with pytest.raises(FlukeRejected) as exc_info:
                meter.set_settings({"Timebase": "200us"}, backup_dir=tmp_path)
            err = exc_info.value
            backups = list(tmp_path.glob("*.fluke-setup.json"))
            assert len(backups) == 1
            assert str(backups[0]) in str(err)
            assert "the meter refused the edited setup" in str(err)
            assert f"acknowledge {ack}" in str(err)
            assert "unchanged" not in str(err)
            assert isinstance(err.__cause__, FlukeRejected)
            assert err.__cause__.ack == err.ack == ack
            assert err.__cause__.command == err.command == "PS"
            assert port.log.count("PS") == attempts
        finally:
            meter.close()
    finally:
        svc.stop()


def test_set_retries_once_on_ack2_when_unchanged(tmp_path):
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_ack2_retry")
        try:
            port.log.clear()
            orig_receive = port._receive_block
            rejected_once = False

            def reject_first_ps(data):
                nonlocal rejected_once
                orig_receive(data)
                if not rejected_once and port._block is None:
                    rejected_once = True
                    port.setup = MANUAL_199C_RAW
                    port._output = port._output[:-2] + b"2\r"

            port._receive_block = reject_first_ps
            res = meter.set_settings({"Timebase": "200us"}, backup_dir=tmp_path)
            assert res.settings["Timebase"] == "200 µs/div"
            assert port.log.count("PS") == 2
        finally:
            meter.close()
    finally:
        svc.stop()


def test_backups_pruned_to_50(tmp_path):
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_prune")
        try:
            for i in range(52):
                tb = "200us" if i % 2 == 0 else "50us"
                meter.set_settings({"Timebase": tb}, backup_dir=tmp_path)
            backups = list(tmp_path.glob("*.fluke-setup.json"))
            assert len(backups) == 50
        finally:
            meter.close()
    finally:
        svc.stop()


def test_lost_hold_after_ps_says_unverified(tmp_path, monkeypatch):
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_lost_hold")
        try:
            real_setup = meter.setup
            calls = 0

            def override_on_readback(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 2:
                    other = FlukeScopeMeter.connect("fluke199c", name="intruder", kind="gui", share=True)
                    try:
                        other.override()
                    finally:
                        other.close()
                return real_setup(*args, **kwargs)

            monkeypatch.setattr(meter, "setup", override_on_readback)
            with pytest.raises(Preempted) as exc_info:
                meter.set_settings({"Timebase": "200us"}, backup_dir=tmp_path)
            backups = list(tmp_path.glob("*.fluke-setup.json"))
            assert len(backups) == 1
            assert exc_info.value.backup == backups[0]
        finally:
            meter.close()
    finally:
        svc.stop()


def test_123_writable_names():
    """The 123's table holds exactly the values the bench wrote and checked (F5c), by the decoded keys'
    names, in table order."""
    with Fluke123.open(None, fake=True) as meter:
        assert tuple(meter.writable_settings()) == (
            "A coupling", "B coupling", "B", "A probe", "B probe", "A range", "B range",
            "A position", "B position", "Timebase", "Trigger source", "Trigger slope",
            "Trigger mode", "Trigger level", "A reading", "B reading")


MANUAL_123 = (Path(__file__).parent / "setup_map" / "18_manual_2026-12-11.bin").read_bytes()


def test_each_123_writable_encodes_what_it_decodes():
    base_nodes = {n.id: n.data for n in parse_setup(MANUAL_123)}
    for name, setting in WRITABLE_123.items():
        current = decode_settings_123(MANUAL_123)
        for val in choices(setting, current):
            edits = setting.encode(val, base_nodes)
            decoded = decode_settings_123(edit_setup(MANUAL_123, edits))
            assert decoded[name] == val, f"{name}={val!r} decoded as {decoded[name]!r}"


def test_123_range_scales_with_probe():
    a_range = WRITABLE_123["A range"]
    scaled = choices(a_range, {"A probe": "10:1"})
    assert scaled[0] == "50 mV/div"
    assert scaled[-1] == "5000 V/div"          # 500 V at 1:1 x 10; _eng has no kV, as the 199C's table
    nodes = {n.id: n.data for n in parse_setup(MANUAL_123)}
    nodes[11] = b"\x03"                                  # A probe 10:1
    # "2 V/div" at 10:1 is 0.2 V at 1:1: 2 x 10^-1, mantissa 0x10, exponent -1 (F5c)
    assert a_range.encode("2 V/div", nodes) == {14: bytes.fromhex("0010ff")}


def test_123_trigger_level_needs_manual():
    nodes = {n.id: n.data for n in parse_setup(MANUAL_123)}
    nodes[115] = b"\x1f"                                 # AUTO on, as found on 2026-12-11
    with pytest.raises(SettingUnavailable, match="MANUAL"):
        WRITABLE_123["Trigger level"].encode("+1.00 div", nodes)


def test_123_trigger_mode_refused_in_roll():
    nodes = {n.id: n.data for n in parse_setup(MANUAL_123)}
    nodes[110] = b"\x00\x02"                             # roll mode, as seen on the front panel
    with pytest.raises(SettingUnavailable, match="roll mode or TrendPlot"):
        WRITABLE_123["Trigger mode"].encode("free run", nodes)


def test_123_reading_encoder_refuses_a_node_that_is_not_six_bytes():
    """I4: the reading encoders share one guard - a missing or short reading node (the two-byte B case the
    decoder shows as unknown) is refused with a ValueError, never sent as an edited three-byte node."""
    nodes = {n.id: n.data for n in parse_setup(MANUAL_123)}
    nodes[22] = b"\x01\x01"                              # the short B-reading case
    with pytest.raises(ValueError, match="22"):
        WRITABLE_123["B reading"].encode("V DC", nodes)
    del nodes[12]                                        # a missing reading node, as refused too
    with pytest.raises(ValueError, match="12"):
        WRITABLE_123["A reading"].encode("V DC", nodes)


def test_123_set_refuses_a_short_reading_node_before_backup_and_ps(tmp_path):
    """I4: the refusal happens in the encoder, before any backup is written and before any PS is sent."""
    with Fluke123.open(None, fake=True) as meter:
        port = meter._link._port
        port.setup = edit_setup(port.setup, {22: b"\x01\x01"})     # the meter now reports a two-byte B reading
        with pytest.raises(ValueError, match="22"):
            meter.set_settings({"B reading": "V DC"}, backup_dir=tmp_path)
        assert list(tmp_path.iterdir()) == []               # no backup was filed
        assert not any(command.startswith("PS") for command in port.log)


def test_123_single_shot_readback_ignores_done_bit(tmp_path):
    """The meter sets byte 0 bit 0x80 of node 110 once a single shot has captured (F5c), so the 123's
    read-back of that node compares with the bit cleared on both sides: the set succeeds and returns
    "single shot"."""
    with Fluke123.open(None, fake=True) as meter:
        port = meter._link._port
        orig_receive = port._receive_block

        def done_after_ps(data):
            orig_receive(data)
            if port._block is None:                      # the block arrived whole: the shot has captured
                port.setup = edit_setup(port.setup, {110: bytes.fromhex("8001")})

        port._receive_block = done_after_ps
        res = meter.set_settings({"Trigger mode": "single shot"}, backup_dir=tmp_path)
        assert res.settings["Trigger mode"] == "single shot"


def test_set_refuses_without_backup_dir(tmp_path):
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_no_backup_dir")
        try:
            port.log.clear()
            with pytest.raises(FlukeError, match="backup"):
                meter.set_settings({"Timebase": "200us"}, backup_dir=None)  # type: ignore[arg-type]
            assert "QS" not in port.log
            assert "PS" not in port.log
            assert list(tmp_path.iterdir()) == []
        finally:
            meter.close()
    finally:
        svc.stop()


def test_set_refused_when_auto_node_missing(tmp_path):
    without_auto = build_setup([n for n in parse_setup(MANUAL_199C_RAW) if n.id != 115])
    svc, port = _start_service_for_199c("scope", without_auto)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_missing_auto")
        try:
            port.log.clear()
            with pytest.raises(FlukeError, match="Turn AUTO off on the meter"):
                meter.set_settings({"Timebase": "200us"}, backup_dir=tmp_path)
            assert "PS" not in port.log
            assert list(tmp_path.iterdir()) == []
        finally:
            meter.close()
    finally:
        svc.stop()


# ---- driver write_blocker (Task 7b, ruling R7-2) ----------------------------------------------------------

def test_write_blocker_is_none_when_auto_off(tmp_path):
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_blocker_off")
        try:
            port.log.clear()
            assert meter.write_blocker() is None
            assert "QS" in port.log          # the answer is read from the meter's present setup
        finally:
            meter.close()
    finally:
        svc.stop()


def test_write_blocker_says_auto_on(tmp_path):
    # qs_scope_200us.bin has node 115 != 00 (AUTO on)
    svc, port = _start_service_for_199c("scope")
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_blocker_on")
        try:
            port.log.clear()
            assert meter.write_blocker() == AUTO_BLOCKER_MESSAGE
            assert "QS" in port.log
        finally:
            meter.close()
    finally:
        svc.stop()


def test_write_blocker_refused_while_recording(tmp_path):
    """The recording guard of `setup()` covers the blocker's read too: a 199C that records is not asked."""
    svc, port = _start_service_for_199c("trend", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_blocker_rec")
        try:
            with pytest.raises(RecordingWouldStop):
                meter.write_blocker()
            assert "QS" not in port.log
        finally:
            meter.close()
    finally:
        svc.stop()


def test_write_blocker_is_none_on_the_123(tmp_path):
    """A model with no writable table has no write blocker, and is not asked for one."""
    with Fluke123.open(None, fake=True) as meter:
        assert meter.write_blocker() is None


def test_writable_settings_with_non_voltage_probe(tmp_path):
    # Node 11 = 0x0e (temperature probe 1 mV/C, as in test_setup_map_199c.py)
    temp_probe_raw = edit_setup(MANUAL_199C_RAW, {11: b"\x0e"})
    svc, port = _start_service_for_199c("scope", temp_probe_raw)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_temp_probe")
        try:
            ws = meter.writable_settings()
            assert ws["A range"] == ()
            assert len(ws["A probe"]) == 6
            assert len(ws["B range"]) == 15
            assert len(ws["Timebase"]) == 28
            with pytest.raises(ValueError, match="A probe"):
                meter.set_settings({"A range": "50 mV/div"}, backup_dir=tmp_path)
            res = meter.set_settings({"A probe": "10:1", "A range": "500 mV/div"}, backup_dir=tmp_path)
            assert res.settings["A probe"] == "10:1"
            assert res.settings["A range"] == "500 mV/div"
        finally:
            meter.close()
    finally:
        svc.stop()


# ---- one snapshot per refresh (ruling R7-4): the driver's optional `block` ------------------------------

def test_settings_from_block_costs_no_traffic(tmp_path):
    """`settings_from` decodes a setup block already read: the settings need no new question to the
    meter, so one guarded snapshot can answer the settings, the choices and the blocker together."""
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_settings_from")
        try:
            block = meter.setup()
            expected = meter.settings()            # the full read, before the log is cleared
            port.log.clear()
            assert meter.settings_from(block) == expected
            assert "QS" not in port.log
        finally:
            meter.close()
    finally:
        svc.stop()


def test_writable_settings_from_a_block_describe_that_block(tmp_path):
    """The choices come from the block handed in, not from a newer setup the meter may hold now
    (R7-4): the worker's one snapshot describes one setup, whatever the meter did since."""
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_ws_snapshot")
        try:
            block = meter.setup()                            # the manual setup: A probe 1:1
            edits = WRITABLE_199C["A probe"].encode("10:1", {n.id: n.data for n in parse_setup(MANUAL_199C_RAW)})
            port.setup = edit_setup(MANUAL_199C_RAW, edits)  # the meter's live setup is 10:1 now
            assert meter.writable_settings(block)["A range"][0] == "2 mV/div"     # the block's probe
            assert meter.writable_settings()["A range"][0] == "20 mV/div"         # the live setup
        finally:
            meter.close()
    finally:
        svc.stop()


def test_writable_settings_from_a_block_costs_no_traffic(tmp_path):
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_ws_block")
        try:
            block = meter.setup()
            expected = meter.writable_settings()   # the full read, before the log is cleared
            port.log.clear()
            assert meter.writable_settings(block) == expected
            assert "QS" not in port.log
        finally:
            meter.close()
    finally:
        svc.stop()


def test_writable_choices_from_decoded_settings_cost_no_traffic():
    """The desk's settings form rebuilds its dependent choices after a write from the settings the meter read
    back (I3), with the driver's own table and no meter traffic: a probe in the settings rescales the
    ranges, and a model with no table says nothing."""
    from metrideck.instruments.fluke.scopemeter import writable_choices
    current = {"A probe": "1:1", "A range": "500 mV/div"}
    assert writable_choices("fluke199c", current)["A range"][0] == "2 mV/div"
    assert writable_choices("fluke199c", {"A probe": "10:1"})["A range"][0] == "20 mV/div"
    assert writable_choices("fluke123", {"A probe": "10:1"})["A range"][0] == "50 mV/div"
    assert writable_choices("fluke123", {})["A range"] == ()       # no probe: no rescaled range
    assert writable_choices("no-such-model", current) == {}


def test_write_blocker_from_a_block_costs_no_traffic(tmp_path):
    svc, port = _start_service_for_199c("scope")             # the sim's default scope setup has AUTO on
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_blocker_block")
        try:
            block = meter.setup()
            port.log.clear()
            assert meter.write_blocker(block) == AUTO_BLOCKER_MESSAGE
            assert "QS" not in port.log
        finally:
            meter.close()
    finally:
        svc.stop()


def test_writable_settings_and_write_blocker_still_read_the_meter_without_a_block(tmp_path):
    """The public no-block behaviour is unchanged (R7-4): each still reads the meter's present setup,
    under the recording guard as it was."""
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_no_block")
        try:
            port.log.clear()
            assert meter.writable_settings()
            assert "QS" in port.log
            port.log.clear()
            assert meter.write_blocker() is None
            assert "QS" in port.log
        finally:
            meter.close()
    finally:
        svc.stop()


def test_set_ps_timeout_reports_uncertain_outcome_and_backup(tmp_path, monkeypatch):
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_ps_timeout")
        try:
            cause = ScopeTimeout("PS timed out")
            monkeypatch.setattr(meter._link, "program_setup", lambda raw: (_ for _ in ()).throw(cause))
            with pytest.raises(FlukeError) as exc_info:
                meter.set_settings({"Timebase": "200us"}, backup_dir=tmp_path)
            assert "write outcome uncertain" in str(exc_info.value).lower()
            backups = list(tmp_path.glob("*.fluke-setup.json"))
            assert len(backups) == 1
            assert str(backups[0]) in str(exc_info.value)
            assert exc_info.value.__cause__ is cause
        finally:
            meter.close()
    finally:
        svc.stop()


def test_set_ack2_retry_check_qs_failure_reports_backup_and_cause(tmp_path, monkeypatch):
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_ack2_qs_fail")
        try:
            monkeypatch.setattr(
                meter._link,
                "program_setup",
                lambda raw: (_ for _ in ()).throw(FlukeRejected("PS", 2, 0, "not valid")),
            )
            real_setup = meter.setup
            cause = ScopeTimeout("QS timed out")
            calls = 0

            def fail_second_qs(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise cause
                return real_setup(*args, **kwargs)

            monkeypatch.setattr(meter, "setup", fail_second_qs)
            with pytest.raises(FlukeError) as exc_info:
                meter.set_settings({"Timebase": "200us"}, backup_dir=tmp_path)
            assert "write outcome uncertain" in str(exc_info.value).lower()
            backups = list(tmp_path.glob("*.fluke-setup.json"))
            assert len(backups) == 1
            assert str(backups[0]) in str(exc_info.value)
            assert exc_info.value.__cause__ is cause
        finally:
            meter.close()
    finally:
        svc.stop()


@pytest.mark.parametrize("cause", [ScopeTimeout("QS timed out"), ProtocolError("bad checksum")])
def test_set_final_readback_timeout_and_parse_error_say_unverified(tmp_path, monkeypatch, cause):
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_readback_fail")
        try:
            real_setup = meter.setup
            calls = 0

            def fail_readback(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise cause
                return real_setup(*args, **kwargs)

            monkeypatch.setattr(meter, "setup", fail_readback)
            with pytest.raises(FlukeError) as exc_info:
                meter.set_settings({"Timebase": "200us"}, backup_dir=tmp_path)
            msg = str(exc_info.value).lower()
            assert "sent" in msg and "not verified" in msg
            backups = list(tmp_path.glob("*.fluke-setup.json"))
            assert len(backups) == 1
            assert str(backups[0]) in str(exc_info.value)
            assert exc_info.value.__cause__ is cause
        finally:
            meter.close()
    finally:
        svc.stop()


def test_set_final_readback_decode_error_says_unverified(tmp_path):
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_decode_fail")
        try:
            orig_receive = port._receive_block

            def corrupt_node_113_after_ps(data):
                orig_receive(data)
                if port._block is None:
                    port.setup = edit_setup(port.setup, {113: bytes.fromhex("000000017f")})

            port._receive_block = corrupt_node_113_after_ps
            with pytest.raises(FlukeError) as exc_info:
                meter.set_settings({"Trigger slope": "falling"}, backup_dir=tmp_path)
            msg = str(exc_info.value).lower()
            assert "sent" in msg and "not verified" in msg
            backups = list(tmp_path.glob("*.fluke-setup.json"))
            assert len(backups) == 1
            assert str(backups[0]) in str(exc_info.value)
            assert isinstance(exc_info.value.__cause__, InvalidOperation)
        finally:
            meter.close()
    finally:
        svc.stop()


def test_set_edited_trigger_position_malformed_readback_raises_readback_error(tmp_path):
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_trig_pos_mismatch")
        try:
            orig_receive = port._receive_block

            def corrupt_node_113_after_ps(data):
                orig_receive(data)
                if port._block is None:
                    port.setup = edit_setup(port.setup, {113: bytes.fromhex("000000017f")})

            port._receive_block = corrupt_node_113_after_ps
            with pytest.raises(SetReadbackError) as exc_info:
                meter.set_settings({"Trigger position": "+1.00 div"}, backup_dir=tmp_path)
            err = exc_info.value
            assert err.setting == "Trigger position"
            assert err.node == 113
            backups = list(tmp_path.glob("*.fluke-setup.json"))
            assert len(backups) == 1
            assert err.backup == backups[0]
        finally:
            meter.close()
    finally:
        svc.stop()


@pytest.mark.parametrize("client_deadline", [False, True], ids=["meter_timeout", "rpc_deadline"])
@pytest.mark.parametrize(("stage", "context"), [
    ("ps", "write outcome uncertain"),
    ("ack2_qs", "write outcome uncertain"),
    ("final_qs", "sent, but not verified"),
])
def test_set_distinguishes_meter_and_rpc_timeouts(tmp_path, monkeypatch, stage, context, client_deadline):
    svc, _ = _start_service_for_199c("scope", MANUAL_199C_RAW)
    finish_rpc = threading.Event()
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_timeout_origin")
        try:
            serial_timeout = ScopeTimeout("simulated serial link timeout")
            program_setup = SerialLink.program_setup
            exchange = SerialLink.exchange
            target = ("fluke_program_setup", None) if stage == "ps" else ("fluke_exchange", "QS")
            target_call = 1 if stage == "ps" else 2
            qs_calls = rpc_calls = 0
            rpc_error = None

            def fail_meter_operation():
                if client_deadline:
                    assert finish_rpc.wait(5), "client never finished waiting for the RPC"
                raise serial_timeout

            def program_or_fail(link, raw):
                if stage == "ps":
                    fail_meter_operation()
                if stage == "ack2_qs":
                    raise FlukeRejected("PS", 2, 0, "not available")
                return program_setup(link, raw)

            def exchange_or_fail(link, command, *args, **kwargs):
                nonlocal qs_calls
                if command == "QS":
                    qs_calls += 1
                    if stage != "ps" and qs_calls == 2:
                        fail_meter_operation()
                return exchange(link, command, *args, **kwargs)

            transport = meter._link.transport
            request = transport._request

            def capture_timeout(header, *args, **kwargs):
                nonlocal rpc_calls, rpc_error
                if (header["op"], header.get("command")) == target:
                    rpc_calls += 1
                    if rpc_calls == target_call and client_deadline:
                        kwargs["deadline_s"] = 0.25
                try:
                    return request(header, *args, **kwargs)
                except ScopeTimeout as exc:
                    rpc_error = exc
                    raise

            monkeypatch.setattr(SerialLink, "program_setup", program_or_fail)
            monkeypatch.setattr(SerialLink, "exchange", exchange_or_fail)
            monkeypatch.setattr(transport, "_request", capture_timeout)
            expected = ScopeTimeout if client_deadline else FlukeError
            with pytest.raises(expected) as exc_info:
                meter.set_settings({"Timebase": "200us"}, backup_dir=tmp_path)

            backup, = tmp_path.glob("*.fluke-setup.json")
            err = exc_info.value
            if client_deadline:
                assert err is rpc_error
                assert err.backup == backup
                assert str(err) == meter.service_lost == f"the MetriDeck service did not finish {target[0]} within 0.25 s of starting it"
                assert isinstance(err.__cause__, socket.timeout)
            else:
                assert context in str(err)
                assert str(backup) in str(err)
                assert err.__cause__ is rpc_error
                assert type(rpc_error) is ScopeTimeout
                assert str(rpc_error) == str(serial_timeout)
                assert meter.service_lost is None
        finally:
            finish_rpc.set()
            meter.close()
    finally:
        svc.stop()


@pytest.mark.parametrize("stage", ["ps", "ack2_qs", "final_qs"])
@pytest.mark.parametrize("factory", [
    lambda: Preempted("lost hold", by={"name": "other"}),
    lambda: ServiceGone("lost connection to the scope service: connection closed"),
    lambda: DsoError("the MetriDeck service is stopping"),
], ids=["Preempted", "ServiceGone", "SlotStopping"])
def test_set_service_and_connection_errors_propagate_unchanged_with_backup(tmp_path, monkeypatch, stage, factory):
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_service_err")
        try:
            cause = factory()
            original_msg = str(cause)
            if stage == "ps":
                monkeypatch.setattr(meter._link, "program_setup", lambda raw: (_ for _ in ()).throw(cause))
            elif stage == "ack2_qs":
                monkeypatch.setattr(
                    meter._link,
                    "program_setup",
                    lambda raw: (_ for _ in ()).throw(FlukeRejected("PS", 2, 0, "not valid")),
                )
                real_setup = meter.setup
                calls = 0

                def fail_ack2_qs(*args, **kwargs):
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        raise cause
                    return real_setup(*args, **kwargs)

                monkeypatch.setattr(meter, "setup", fail_ack2_qs)
            else:
                real_setup = meter.setup
                calls = 0

                def fail_final_qs(*args, **kwargs):
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        raise cause
                    return real_setup(*args, **kwargs)

                monkeypatch.setattr(meter, "setup", fail_final_qs)

            with pytest.raises(type(cause)) as exc_info:
                meter.set_settings({"Timebase": "200us"}, backup_dir=tmp_path)
            err = exc_info.value
            assert err is cause
            assert str(err) == original_msg
            backups = list(tmp_path.glob("*.fluke-setup.json"))
            assert len(backups) == 1
            assert err.backup == backups[0]
        finally:
            meter.close()
    finally:
        svc.stop()


@pytest.mark.parametrize("stage", ["ps_refused", "readback_mismatch", "decode", "protocol", "timeout"],
                         ids=["PS refusal", "SetReadbackError", "decode failure",
                              "ProtocolError", "meter ScopeTimeout"])
def test_every_post_backup_exit_carries_the_backup_on_the_exception(tmp_path, monkeypatch, stage):
    """R7-15: once the backup is written, every exception that leaves `set_settings` carries the backup's
    path as `.backup` - the meter's refusals, the read-back mismatch, the decode failure, and the wrapped
    protocol and meter timeouts - not only the service and connection errors that already did. The message
    texts are unchanged; only the attribute is added, so a caller can classify by the backup alone."""
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_backup_attribute")
        try:
            if stage == "ps_refused":
                monkeypatch.setattr(
                    meter._link, "program_setup",
                    lambda raw: (_ for _ in ()).throw(FlukeRejected("PS", 1, 0, "AUTO is on")))
            elif stage == "readback_mismatch":
                real_program = meter._link.program_setup

                def program_then_drop(raw):
                    real_program(raw)
                    port.setup = MANUAL_199C_RAW

                monkeypatch.setattr(meter._link, "program_setup", program_then_drop)
            elif stage == "decode":
                real_program = meter._link.program_setup

                def program_then_corrupt(raw):
                    real_program(raw)
                    port.setup = edit_setup(port.setup, {113: bytes.fromhex("000000017f")})

                monkeypatch.setattr(meter._link, "program_setup", program_then_corrupt)
            elif stage == "protocol":
                monkeypatch.setattr(
                    meter._link, "program_setup",
                    lambda raw: (_ for _ in ()).throw(ProtocolError("bad checksum")))
            else:  # the meter's own timeout leaves the link usable, so it is wrapped as uncertain
                monkeypatch.setattr(
                    meter._link, "program_setup",
                    lambda raw: (_ for _ in ()).throw(ScopeTimeout("PS timed out")))
            expected = {"ps_refused": FlukeRejected, "readback_mismatch": SetReadbackError}.get(stage, FlukeError)
            with pytest.raises(expected) as exc_info:
                meter.set_settings({"Timebase": "200us"}, backup_dir=tmp_path)
            backups = list(tmp_path.glob("*.fluke-setup.json"))
            assert len(backups) == 1, "the backup was not written before the PS"
            assert exc_info.value.backup == backups[0]
        finally:
            meter.close()
    finally:
        svc.stop()


@pytest.mark.parametrize("stage, expected_phase", [
    ("interrupt_after_ps", "PS sent, not verified"),
    ("interrupt_during_ps", "PS sent or sending, outcome uncertain"),
    ("override_during_ps", "PS sent or sending, outcome uncertain"),
    ("override_after_ps", "PS sent, not verified"),
], ids=["Ctrl+C after an accepted PS", "Ctrl+C as the block goes out",
        "override as the block goes out", "override after the PS"])
def test_every_exception_leaving_the_transaction_carries_its_phase(tmp_path, monkeypatch, stage, expected_phase):
    """Final review finding 7, with the phase fix (final-rereview "New breakage"): the driver records the
    phase and the backup path on ANY exception leaving the transaction after the backup - a
    KeyboardInterrupt or a Preempted included - re-raised as its own class. The phase turns uncertain
    immediately BEFORE the block goes out (between the guard's IS check and the `PS`), so an interrupt or
    a takeover while the block is being sent - after its acknowledge, during the link's post-ack settle,
    or with the acknowledge lost - reports the uncertain outcome, never "before PS"; only a guard refusal
    that sent nothing still says "before PS"."""
    svc, port = _start_service_for_199c("scope", MANUAL_199C_RAW)
    try:
        meter = FlukeScopeMeter.connect("fluke199c", name="test_phase")
        try:
            cause = (KeyboardInterrupt() if stage.startswith("interrupt")
                     else Preempted("lost hold", by={"name": "other"}))
            if stage.endswith("during_ps"):
                monkeypatch.setattr(meter._link, "program_setup",
                                    lambda raw: (_ for _ in ()).throw(cause))
            else:
                real_setup = meter.setup
                calls = 0

                def fail_after_ps(*args, **kwargs):
                    nonlocal calls
                    calls += 1
                    if calls == 2:                 # the verification read: the PS was accepted before it
                        raise cause
                    return real_setup(*args, **kwargs)

                monkeypatch.setattr(meter, "setup", fail_after_ps)
            with pytest.raises(type(cause)) as exc_info:
                meter.set_settings({"Timebase": "200us"}, backup_dir=tmp_path)
            err = exc_info.value
            assert err.phase == expected_phase
            backups = list(tmp_path.glob("*.fluke-setup.json"))
            assert len(backups) == 1
            assert err.backup == backups[0]
        finally:
            meter.close()
    finally:
        svc.stop()


def test_writable_grid_and_level_origin_come_from_the_models_data():
    """Final review findings 3 and 4: the division grid a setting resolves against, and the reference the
    trigger level's divisions are measured from, live in the model's data - exposed with no meter traffic:
    the 123's Position and Level grid is -3.96..3.96 div in 0.04 steps and its level is measured from
    screen centre; the 199C's is -4..4 div and its level from the source trace's zero."""
    from metrideck.instruments.fluke.scopemeter import level_origin, writable_grid
    assert writable_grid("fluke123", "A position") == (Decimal("-3.96"), Decimal("3.96"), Decimal("0.04"))
    assert writable_grid("fluke123", "B position") == (Decimal("-3.96"), Decimal("3.96"), Decimal("0.04"))
    assert writable_grid("fluke123", "Trigger level") == (Decimal("-3.96"), Decimal("3.96"), Decimal("0.04"))
    assert writable_grid("fluke123", "Trigger position") is None      # the 123's table names no such setting
    assert writable_grid("fluke199c", "A position") == (Decimal("-4"), Decimal("4"), Decimal("0.04"))
    assert writable_grid("fluke199c", "Trigger level") == (Decimal("-4"), Decimal("4"), Decimal("0.04"))
    assert writable_grid("fluke199c", "Trigger position") == (Decimal("-12"), Decimal("1000"), Decimal("0.04"))
    assert writable_grid("fluke190", "A position") is None            # a model with no writable table
    assert writable_grid("fluke123", "Timebase") is None              # a writable setting with no grid
    assert level_origin("fluke123") == "screen_centre"
    assert level_origin("fluke199c") == "source_zero"
    assert level_origin("fluke190") == "source_zero"                  # a model with no map: the default
