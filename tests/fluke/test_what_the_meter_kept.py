"""A setting that the meter did not take, and a number that it says is none, are not passed on as good."""
from decimal import Decimal
from pathlib import Path

import pytest
from click.testing import CliRunner

import metrideck.cli_fluke as cli_fluke
from metrideck.cli import main as cli
from metrideck.instruments.fluke import codec, setup_map_190, setup_map_199c
from metrideck.instruments.fluke.link import Reply, SerialLink
from metrideck.instruments.fluke.profiles import PROFILE_190_II_2CH, PROFILE_199C
from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter
from metrideck.instruments.fluke.sim190 import FakeFluke190Port
from metrideck.instruments.fluke.sim199c import FakeFluke199CPort
from metrideck.instruments.fluke.writable import SetReadbackError, SettingUnavailable, parse_unit_value

FIXTURES = Path(__file__).parent / "fixtures"


class Stub:
    """A meter with the setup `raw`; what it makes of a new one is up to `keeps`."""

    def __init__(self, profile, folder, raw, keeps=lambda sent: sent, answers=None):
        self.profile, self.model, self.raw, self.keeps, self.answers = profile, profile.model_id, raw, keeps, answers or {}
        self.identity = (FIXTURES / folder / "id.bin").read_bytes().decode("ascii").strip()
        self.sent = []

    def exchange(self, cmd, _reply, **_kw):
        return self.answers.get(cmd) or (b"14568" if cmd == "IS" else self.raw)

    def program_setup(self, data):
        self.sent.append(data)
        self.raw = self.keeps(data)

    def close(self):
        pass


def stub_190(keeps=lambda sent: sent, edits=None, answers=None):
    raw = (FIXTURES / "190-202" / "qs_scope.bin").read_bytes()
    return Stub(PROFILE_190_II_2CH, "190-202", codec.edit_setup(raw, edits) if edits else raw, keeps, answers)


def nodes_of(raw):
    return {n.id: n.data for n in codec.parse_setup(raw)}


@pytest.mark.parametrize("kept, what", [({63: b"\x0b"}, "DMM probe"), ({60: b"\x40"}, "DMM relative"),
                                        ({60: b"\x80"}, "auto range")])
def test_set_dmm_checks_probe_relative_and_auto_range(tmp_path, kept, what):
    meter = FlukeScopeMeter(stub_190(lambda sent: codec.edit_setup(sent, kept)))
    with pytest.raises(SetReadbackError, match=what) as e:
        meter.set_dmm("A DC", tmp_path, relative=True, probe="100 mV/A")
    assert e.value.backup.is_file()


def test_set_dmm_of_a_meter_that_keeps_it(tmp_path):
    settings = FlukeScopeMeter(stub_190()).set_dmm("A DC", tmp_path, relative=True, probe="100 mV/A").settings
    assert (settings["DMM probe"], settings["DMM relative"]) == ("100 mV/A", "on")


def test_exit_dmm_checks_that_the_meter_screen_is_gone(tmp_path):
    dmm = {40: b"\x02", 43: b"\x01"}
    with pytest.raises(SetReadbackError, match="View"):
        FlukeScopeMeter(stub_190(lambda sent: codec.edit_setup(sent, {43: b"\x01"}), dmm)).exit_dmm(tmp_path)
    assert FlukeScopeMeter(stub_190(edits=dmm)).exit_dmm(tmp_path).settings["View"] == "Scope"


def test_a_199c_that_falls_into_full_auto_is_noticed(tmp_path):
    """AUTO may happen to choose the very range that was asked for."""
    raw = (FIXTURES / "199c" / "qs_normal_200us.bin").read_bytes()
    number = setup_map_199c._encode_number
    auto = codec.edit_setup(raw, {14: number(Decimal(4)), 111: number(Decimal("0.24")), 115: b"\x1f"})
    meter = FlukeScopeMeter(Stub(PROFILE_199C, "199c", raw, lambda _sent: auto))
    with pytest.raises(SetReadbackError, match="full AUTO"):
        meter.set_settings({"A range": "5 V/div"}, tmp_path)
    meter = FlukeScopeMeter(Stub(PROFILE_199C, "199c", raw))
    assert meter.set_settings({"A range": "5 V/div"}, tmp_path).settings["A range"] == "5 V/div"


def test_a_reading_that_the_meter_calls_invalid_has_no_value():
    got = FlukeScopeMeter(stub_190(answers={
        "QM": b"11,0,1,1,3,0,0.01,21,1,2,1,3,0,0.01", "QM 11": b"12.34E+00", "QM 21": b"1.00E+00"})).readings_with_sources()
    assert (got["R1"].valid, got["R1"].value) == (False, None) and (got["R2"].valid, got["R2"].value) == (True, 1.0)


@pytest.mark.parametrize("text, value", [("5 MV/div", None), ("1 Ms/div", None), ("5 mV/div", (Decimal("0.005"), "v")),
                                         ("1 KV", (Decimal(1000), "v")), ("1 ms", (Decimal("0.001"), "s"))])
def test_mega_is_not_milli(text, value):
    assert parse_unit_value(text) == value


def test_the_cli_refuses_mega(monkeypatch, tmp_path):
    monkeypatch.setattr("metrideck.desk.config.DeskConfig.load",
                        lambda: type("Cfg", (), {"captures_dir": tmp_path, "logs_dir": tmp_path})())
    assert CliRunner().invoke(cli, ["fluke", "--fake", "set", "A range", "5 MV/div"]).exit_code == 2


def test_a_trigger_position_at_a_slow_timebase_is_refused_with_the_reason(tmp_path):
    stub = stub_190()
    with pytest.raises(SettingUnavailable, match="40 ms/div"):
        FlukeScopeMeter(stub).set_settings({"Timebase": "40 ms/div", "Trigger position": "+4 div"}, tmp_path)
    assert stub.sent == []
    FlukeScopeMeter(stub).set_settings({"Timebase": "20 ms/div", "Trigger position": "+4 div"}, tmp_path)
    assert setup_map_190._number(nodes_of(stub.raw)[113]) == Decimal("0.08")


def test_the_write_timeout_is_the_old_one_after_a_screen(monkeypatch):
    port = FakeFluke190Port(channels=2)
    link = SerialLink("FAKE", profile=PROFILE_190_II_2CH, open_port=lambda *_a, **_kw: port)
    link.open()
    now, read, seen, write = [100.0], port.read, [], port.write

    def slow_read(size=1):
        data = read(size)
        now[0] += 59.95 if data == b"," else 0.0            # of the 60 s for a screen
        return data

    monkeypatch.setattr("metrideck.instruments.fluke.link.time.monotonic", lambda: now[0])
    monkeypatch.setattr(port, "read", slow_read)
    monkeypatch.setattr(port, "write", lambda data: seen.append(port.write_timeout) or write(data))
    try:
        port.write_timeout = 1
        link.exchange("QP 0,12,B", Reply.SCREEN)
        assert min(seen) < 0.1 and port.write_timeout == 1
    finally:
        link.close()


def test_the_memory_list_does_not_name_a_refusal_that_was_none(monkeypatch):
    port = FakeFluke199CPort(mode="scope", qs_shows_live=True, manual_register=15)
    link = SerialLink("FAKE", profile=PROFILE_199C, open_port=lambda *_a, **_kw: port)
    link.open()
    monkeypatch.setattr(cli_fluke, "_open", lambda _ctx: FlukeScopeMeter(link))
    said = CliRunner().invoke(cli, ["fluke", "memory", "list"]).output
    assert "register 15: may hold a setup" in said and "refused" not in said


def test_an_error_names_the_files_that_were_written_before_it():
    with pytest.raises(cli_fluke.CliError, match=r"disk full \(saved before that: a.npz, b.png\)") as e:
        with cli_fluke.saying_what_was_saved({"npz": "a.npz", "plot": "b.png"}):
            raise OSError("disk full")
    assert e.value.exit_code == 2
    with pytest.raises(OSError, match="^disk full$"), cli_fluke.saying_what_was_saved({}):
        raise OSError("disk full")
