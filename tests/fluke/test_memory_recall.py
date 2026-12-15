"""Tests for Fluke family expansion (120 / 190C siblings) and saved device memory recall (P2.2)."""
from __future__ import annotations

import json
from importlib.resources import files
from pathlib import Path

import pytest
from click.testing import CliRunner

from metrideck import cli
from metrideck.errors import FlukeRejected, ProtocolError, RecordingWouldStop
from metrideck.instruments.fluke import Fluke123, MemoryRegister
from metrideck.instruments.fluke import link as link_module
from metrideck.instruments.fluke.codec import edit_setup
from metrideck.instruments.fluke.profiles import (
    PROFILE_123, PROFILE_124, PROFILE_125,
    PROFILE_190_II,
    PROFILE_192C, PROFILE_196C, PROFILE_199C, PROFILE_215C, PROFILE_225C,
    PROFILES,
)
from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter
from metrideck.instruments.fluke.sim123 import FakeFluke123Port
from metrideck.instruments.fluke.sim199c import FakeFluke199CPort
from metrideck.instruments.models import MODELS
from metrideck.instruments.registry import add_instrument


@pytest.fixture(autouse=True)
def fast_link(monkeypatch):
    for name in ("_PAUSE_S", "_CHAR_GAP_S", "_SETTLE_S", "_STATUS_PAUSE_S"):
        monkeypatch.setattr(link_module, name, 0.0)
    monkeypatch.setattr(link_module, "_RETRY_PAUSES_S", (0.0, 0.0, 0.0))


def _link_for(port, profile):
    link = link_module.SerialLink(
        "FAKE",
        profile=profile,
        open_port=lambda *_a, **_kw: port,
    )
    link.open()
    return link


def test_family_profiles_match_models_and_preserve_tested_firmware_labels():
    for model_id, profile, id_reply in (
        ("fluke124", PROFILE_124, "FLUKE 124;V03.00;2000-01-01;English"),
        ("fluke125", PROFILE_125, "FLUKE 125;V04.01;2005-01-01;English"),
        ("fluke192c", PROFILE_192C, "FLUKE 192C;V08.04;2009-11-05"),
        ("fluke196c", PROFILE_196C, "FLUKE 196C;V08.04;2009-11-05"),
        ("fluke215c", PROFILE_215C, "FLUKE 215C;V08.04;2009-11-05"),
        ("fluke225c", PROFILE_225C, "FLUKE 225C;V08.04;2009-11-05"),
    ):
        assert PROFILES[model_id] is profile
        assert profile.id_match(id_reply)
        assert not profile.id_match("FLUKE 123;V02.04")
        assert not profile.id_match("FLUKE 199C;V08.04")
        desc = MODELS[model_id]
        assert desc.addable is True
        assert desc.tested_firmware is None
        assert desc.channels == profile.inputs
        assert desc.readings == tuple(profile.reading_fields)

    assert MODELS["fluke123"].tested_firmware == "V02.04"
    assert MODELS["fluke199c"].tested_firmware == "V08.04"


def test_list_memory_registers_123_skips_empty_and_decodes_occupied():
    port = FakeFluke123Port(mode="scope")
    qs_scope = (files("metrideck.instruments.fluke") / "sim_data/123/qs_scope.bin").read_bytes()
    port.registers[2] = qs_scope
    port.registers[7] = qs_scope

    with Fluke123(_link_for(port, PROFILE_123)) as meter:
        entries = meter.list_memory_registers()

    assert [e.register for e in entries] == [2, 7]
    assert all(isinstance(e, MemoryRegister) for e in entries)
    assert entries[0].nodes == 29
    assert "AUTO" in entries[0].text
    assert entries[0].settings


def test_list_memory_registers_199c_respects_recording_guard_and_15_slots():
    port = FakeFluke199CPort(mode="trend")
    with FlukeScopeMeter(_link_for(port, PROFILE_199C)) as meter:
        with pytest.raises(RecordingWouldStop):
            meter.list_memory_registers()
    assert not any(cmd.startswith("QS") for cmd in port.log)

    idle = FakeFluke199CPort(mode="scope")
    qs_199c = (files("metrideck.instruments.fluke") / "sim_data/199c/qs_scope_200us.bin").read_bytes()
    idle.stored[1] = qs_199c
    idle.stored[15] = qs_199c
    with FlukeScopeMeter(_link_for(idle, PROFILE_199C)) as meter:
        entries = meter.list_memory_registers()
    assert [e.register for e in entries] == [1, 15]
    # a 199C answers QS n with its live setup (hardware-notes 199C-6, 2026-12-14): held, contents not known
    assert not any(e.readable or e.settings or e.nodes for e in entries)


def test_list_memory_registers_refused_on_190_series_ii():
    class _Stub190Link:
        profile = PROFILE_190_II
        model = "fluke190"
        identity = "FLUKE 190-504;V11.00"

        def exchange(self, *args, **kwargs):
            raise AssertionError("should not send commands")

        def close(self):
            pass

    meter = FlukeScopeMeter(_Stub190Link())
    with pytest.raises(ProtocolError, match="listing stored memory registers"):
        meter.list_memory_registers()


def test_recall_and_capture_123_and_199c_guard():
    port = FakeFluke123Port(mode="scope")
    qs_scope = (files("metrideck.instruments.fluke") / "sim_data/123/qs_scope.bin").read_bytes()
    port.registers[3] = qs_scope

    with Fluke123(_link_for(port, PROFILE_123)) as meter:
        captured, settings = meter.recall_and_capture(3, "A")
    assert 1 in captured.traces
    assert settings["Fluke recalled register"] == "3"
    assert "RS 3" in port.log

    # Recording guard prevents RS on 199C when TrendPlot is active
    rec = FakeFluke199CPort(mode="trend")
    with FlukeScopeMeter(_link_for(rec, PROFILE_199C)) as meter:
        with pytest.raises(RecordingWouldStop):
            meter.recall_and_capture(1, "A")
    assert not any(cmd.startswith("RS") for cmd in rec.log)

    # Validation happens before sending RS (e.g. minmax refused on 199C)
    idle = FakeFluke199CPort(mode="scope")
    with FlukeScopeMeter(_link_for(idle, PROFILE_199C)) as meter:
        with pytest.raises(ValueError, match="min/max"):
            meter.recall_and_capture(1, "A", minmax=True)
    assert not any(cmd.startswith("RS") for cmd in idle.log)


def test_recall_and_capture_backs_up_the_setup_first_and_says_the_capture_is_live(tmp_path):
    """Review finding 3: `RS` replaces the meter's setup, so the setup it had is saved before it; the 199C does
    not hold after `RS`, so the traces are a live capture under the recalled setup, and the settings say so."""
    port = FakeFluke199CPort(mode="scope")
    had = port.setup
    port.stored[2] = edit_setup(had, {111: bytes.fromhex("0000001800")})
    with FlukeScopeMeter(_link_for(port, PROFILE_199C)) as meter:
        _captured, settings = meter.recall_and_capture(2, "A", backup_dir=tmp_path)
    (backup,) = tmp_path.glob("*.fluke-setup.json")
    assert bytes.fromhex(json.loads(backup.read_text(encoding="utf-8"))["raw_hex"]) == had
    assert settings["Fluke setup backup"] == str(backup)
    assert settings["Fluke capture"] == "live, under setup register 2 as recalled"
    commands = [line.split(" ")[0] for line in port.log]
    assert commands.index("QS") < commands.index("RS") < commands.index("QW")

    # a capture that fails after the recall says the meter has the recalled setup, and where the old one is
    port = FakeFluke199CPort(mode="scope")
    port.stored[2] = port.setup
    with FlukeScopeMeter(_link_for(port, PROFILE_199C)) as meter:
        def fails(*_args, **_kwargs):
            raise ProtocolError("the transfer broke off")
        meter.capture = fails
        with pytest.raises(ProtocolError) as err:
            meter.recall_and_capture(2, "A", backup_dir=tmp_path / "again")
    assert err.value.recalled == 2
    assert err.value.backup is not None and err.value.backup.parent == tmp_path / "again"


def test_recall_and_capture_leaves_out_an_input_the_recalled_setup_has_off(tmp_path):
    """The bench, 2026-12-14: register 15's setup had B off, and after `RS 15` the 199C refused `QW 20`, so a
    Recall & capture of A+B saved nothing. The inputs the recalled setup has on are captured, and the settings
    say which one was left out. Asked for B alone, the meter's own refusal still comes back."""
    port = FakeFluke199CPort(mode="scope")
    port.stored[15] = edit_setup(port.setup, {20: b"\x00\x00"})          # input B off
    with FlukeScopeMeter(_link_for(port, PROFILE_199C)) as meter:
        captured, settings = meter.recall_and_capture(15, "AB", backup_dir=tmp_path)
    assert list(captured.traces) == [1]
    assert settings["Fluke inputs not captured"] == "B (off in setup register 15)"
    assert "QW 20" not in port.log
    assert "QW 10" in port.log

    only_b = FakeFluke199CPort(mode="scope")
    only_b.stored[15] = port.stored[15]
    with FlukeScopeMeter(_link_for(only_b, PROFILE_199C)) as meter:
        with pytest.raises(FlukeRejected) as err:
            meter.recall_and_capture(15, "B", backup_dir=tmp_path)
    assert err.value.command == "QW 20" and err.value.recalled == 15

    both = FakeFluke199CPort(mode="scope")                                  # B on: both are captured
    both.stored[15] = both.setup
    with FlukeScopeMeter(_link_for(both, PROFILE_199C)) as meter:
        captured, settings = meter.recall_and_capture(15, "AB", backup_dir=tmp_path)
    assert sorted(captured.traces) == [1, 2] and "Fluke inputs not captured" not in settings


def test_cli_fluke_memory_list_and_recall(tmp_path, monkeypatch):
    from metrideck.instruments.fluke import sim123

    qs_scope = (files("metrideck.instruments.fluke") / "sim_data/123/qs_scope.bin").read_bytes()

    def seeded_fake_link(**kwargs):
        port = FakeFluke123Port(mode=kwargs.get("mode", "scope"))
        port.registers[4] = qs_scope
        return _link_for(port, PROFILE_123)

    monkeypatch.setattr(sim123, "fake_link", seeded_fake_link)
    runner = CliRunner()

    res_list = runner.invoke(cli.main, ["--json", "fluke", "--fake", "memory", "list"])
    assert res_list.exit_code == 0, res_list.output
    payload = json.loads(res_list.output)
    assert [r["register"] for r in payload["registers"]] == [4]

    csv_out = tmp_path / "recalled.csv"
    res_recall = runner.invoke(cli.main, ["--json", "fluke", "--fake", "memory", "recall", "4", "A",
                                          "--csv", str(csv_out)])
    assert res_recall.exit_code == 0, res_recall.output
    rec_data = json.loads(res_recall.output)
    assert rec_data["register"] == 4
    assert "A" in rec_data["channels"]
    assert csv_out.is_file() and csv_out.stat().st_size > 0


def test_cli_setup_show_register_accepts_15_for_199c_and_configured_meters_generalized(tmp_path, monkeypatch):
    reg = tmp_path / "instruments.json"
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(reg))
    add_instrument("fluke199c", "COM6", path=reg)

    from metrideck import cli_fluke
    meters = cli_fluke._configured_meters()
    assert [m.model for m in meters] == ["fluke199c"]

    # Direct open of 199C with --register 15 passes Click's _QsRegister bound (previously capped at 10)
    idle = FakeFluke199CPort(mode="scope")
    qs_199c = (files("metrideck.instruments.fluke") / "sim_data/199c/qs_scope_200us.bin").read_bytes()
    idle.stored[15] = qs_199c
    monkeypatch.setattr(cli_fluke, "refuse_port_held_by_service", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli_fluke, "SerialLink", lambda port, profile=PROFILE_123: link_module.SerialLink(
        port, profile=profile, open_port=lambda *_a, **_kw: idle))

    runner = CliRunner()
    res = runner.invoke(cli.main, ["--json", "-i", "fluke199c", "fluke", "--direct",
                                   "setup", "show", "--register", "15"])
    assert res.exit_code == 0, res.output
    shown = json.loads(res.output)
    assert shown["nodes"] > 0
    assert "answers QS 15 with its live setup" in shown["warning"]     # in the JSON, not mixed into it
