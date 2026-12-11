"""Setup blocks on the Fluke 123 model: read, save to a file, and restore verbatim, driven through a real
`SerialLink` against the simulated meter. A block goes back to the meter only exactly as it came from it
(spec A2), so every refusal here must happen before a single byte is sent. Time is simulated, as in
test_link.py."""
import hashlib
import json
import os
import time
from datetime import datetime
from importlib.resources import files
from pathlib import Path

import pytest

from freescope.errors import FlukeRejected, ProtocolError, ScopeTimeout
from freescope.instruments.fluke import Fluke123
from freescope.instruments.fluke.codec import edit_setup, parse_setup
from freescope.instruments.fluke.setup_map_123 import decode_settings

from .wire import sent

SIM = files("freescope.instruments.fluke") / "sim_data/123"
SCOPE = (SIM / "qs_scope.bin").read_bytes()
TREND = (SIM / "qs_trend.bin").read_bytes()


class SimClock:
    def __init__(self):
        self.now = 1000.0

    def sleep(self, seconds):
        self.now += seconds

    def monotonic(self):
        return self.now


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    sim = SimClock()
    monkeypatch.setattr(time, "sleep", sim.sleep)
    monkeypatch.setattr(time, "monotonic", sim.monotonic)
    return sim


@pytest.fixture
def meter():
    with Fluke123.open(None, fake=True) as model:
        yield model


def port_of(model):
    return model._link._port


@pytest.fixture
def wire(meter, monkeypatch):
    """Every write to the serial port from here on, byte for byte."""
    port = port_of(meter)
    writes = []
    write = port.write

    def record(data):
        writes.append(bytes(data))
        return write(data)

    monkeypatch.setattr(port, "write", record)
    return writes


@pytest.fixture
def saved(meter, tmp_path):
    """A setup file saved from the simulated meter in its recorded scope setup."""
    return meter.save_setup(tmp_path / "bench")


def contents(path):
    return json.loads(path.read_text(encoding="utf-8"))


def rewrite(path, **changes):
    path.write_text(json.dumps({**contents(path), **changes}), encoding="utf-8")


def with_raw(path, raw):
    """Put `raw` in the file with a matching sha256, so only the other checks can refuse it."""
    rewrite(path, raw_hex=raw.hex(), sha256=hashlib.sha256(raw).hexdigest())


def assert_refused(meter, wire, path, reason):
    wire.clear()
    with pytest.raises(ValueError, match=reason):
        meter.load_setup(path)
    assert "PS" not in port_of(meter).log
    assert wire == []                                   # refused before any byte went to the meter


# ---- read ---------------------------------------------------------------------------------------------

def test_setup_returns_the_block_as_received(meter):
    block = meter.setup()
    assert block.raw == SCOPE
    assert block.nodes == parse_setup(SCOPE) and len(block.nodes) == 29
    assert "T:500µs" in block.text.split()
    assert port_of(meter).log[-1] == "QS"


def test_setup_of_a_register_asks_for_that_register(meter):
    meter.store_setup(10)
    port_of(meter).setup = TREND                        # the present setup is now another one
    assert meter.setup(10).raw == SCOPE
    assert port_of(meter).log[-1] == "QS 10"
    assert meter.setup().raw == TREND


@pytest.mark.parametrize("register", [0, 11, -1, True, 1.0, "1"])
def test_setup_refuses_a_bad_register_before_sending(meter, wire, register):
    with pytest.raises(ValueError, match="1 to 10"):
        meter.setup(register)
    assert wire == []


def test_setup_is_asked_again_when_a_busy_meter_refuses_it(meter):
    port_of(meter).reject_next = [1]
    assert meter.setup().raw == SCOPE


# ---- save ---------------------------------------------------------------------------------------------

def test_save_setup_writes_the_whole_file(meter, tmp_path):
    before = datetime.now().replace(microsecond=0)
    path = meter.save_setup(str(tmp_path / "bench"))
    assert path == tmp_path / "bench.fluke-setup.json"
    data = contents(path)
    assert before <= datetime.fromisoformat(data.pop("saved")) <= datetime.now()
    assert data.pop("settings") == decode_settings(SCOPE)
    assert data == {"format": 1, "model": "Fluke 123", "firmware": "V02.04", "text": meter.setup().text,
                    "raw_hex": SCOPE.hex(), "sha256": hashlib.sha256(SCOPE).hexdigest()}
    assert "T:500µs".encode("utf-8") in path.read_bytes()


def test_saved_setup_includes_decoded_settings(meter, tmp_path):
    path = meter.save_setup(tmp_path / "bench")
    data = contents(path)
    assert data["settings"] == decode_settings(bytes.fromhex(data["raw_hex"])) == meter.settings()
    assert data["settings"]["Timebase"] == "500 µs/div"
    assert data["format"] == 1


def test_a_saved_setup_without_settings_still_loads(meter, wire, saved):
    data = contents(saved)
    del data["settings"]
    saved.write_text(json.dumps(data), encoding="utf-8")
    wire.clear()
    meter.load_setup(saved)
    assert [sent(wire)[0], b"".join(sent(wire)[1:])] == [b"\x11PS\r", SCOPE]               # the block, verbatim


@pytest.mark.parametrize("name, expected", [
    ("a.fluke-setup.json", "a.fluke-setup.json"),
    ("A.FLUKE-SETUP.JSON", "A.FLUKE-SETUP.JSON"),
    ("run.2", "run.2.fluke-setup.json"),
    ("b.json", "b.json.fluke-setup.json"),
])
def test_save_setup_appends_the_suffix_only_when_missing(meter, tmp_path, name, expected):
    assert meter.save_setup(tmp_path / name) == tmp_path / expected
    assert [p.name for p in tmp_path.iterdir()] == [expected]


@pytest.mark.parametrize("exists", [False, True])
def test_save_setup_writes_nothing_when_the_read_fails(meter, tmp_path, exists):
    path = tmp_path / "bench.fluke-setup.json"
    if exists:
        path.write_bytes(b"the earlier file")
    port_of(meter).truncate_next_reply = True
    with pytest.raises((ProtocolError, ScopeTimeout)):
        meter.save_setup(path)
    assert (path.read_bytes() == b"the earlier file") if exists else not path.exists()


def break_the_write(monkeypatch, half=True):
    """The file write fails part-way (a full disk): `half` of the bytes get written first."""
    real = os.fdopen

    def fdopen(fd, mode="r", *args, **kwargs):
        handle = real(fd, mode, *args, **kwargs)
        write = handle.write

        def failing(data):
            if half:
                write(data[:len(data) // 2])
            raise OSError(28, "No space left on device")

        handle.write = failing
        return handle

    monkeypatch.setattr(os, "fdopen", fdopen)


@pytest.mark.parametrize("failure", ["write", "replace"])
def test_a_failed_save_setup_keeps_the_earlier_file_and_leaves_no_temp_file(meter, tmp_path, monkeypatch, failure):
    path = tmp_path / "bench.fluke-setup.json"
    path.write_bytes(b"the earlier file")
    if failure == "write":
        break_the_write(monkeypatch)
    else:
        monkeypatch.setattr(os, "replace", lambda *args: (_ for _ in ()).throw(OSError("denied")))
    with pytest.raises(OSError) as e:
        meter.save_setup(path)
    assert e.value.args[0] in (28, "denied")                  # the original error, not a cleanup error
    assert path.read_bytes() == b"the earlier file"
    assert list(tmp_path.iterdir()) == [path]


def test_a_failed_save_setup_to_a_new_name_leaves_nothing(meter, tmp_path, monkeypatch):
    break_the_write(monkeypatch)
    with pytest.raises(OSError):
        meter.save_setup(tmp_path / "new")
    assert list(tmp_path.iterdir()) == []


def test_a_failed_cleanup_does_not_hide_the_write_error(meter, tmp_path, monkeypatch):
    break_the_write(monkeypatch)
    monkeypatch.setattr(Path, "unlink", lambda *args, **kwargs: (_ for _ in ()).throw(PermissionError("busy")))
    with pytest.raises(OSError) as e:
        meter.save_setup(tmp_path / "new")
    assert e.value.errno == 28


def test_save_setup_replaces_an_earlier_file_whole(meter, tmp_path):
    path = tmp_path / "bench.fluke-setup.json"
    path.write_bytes(b"x" * 100_000)                          # longer than the new file
    meter.save_setup(path)
    assert contents(path)["raw_hex"] == SCOPE.hex()
    assert [p.name for p in tmp_path.iterdir()] == [path.name]


def test_save_setup_to_a_missing_folder_is_refused_before_the_meter_is_asked(meter, tmp_path):
    port = port_of(meter)
    before = len(port.log)
    with pytest.raises(FileNotFoundError, match="does not exist"):
        meter.save_setup(tmp_path / "absent" / "bench")
    assert port.log[before:] == []


# ---- load ---------------------------------------------------------------------------------------------

def test_save_then_load_sends_identical_bytes(meter, wire, saved):
    port = port_of(meter)
    port.setup = TREND                                  # the meter was changed after the save
    wire.clear()
    meter.load_setup(str(saved))
    assert [sent(wire)[0], b"".join(sent(wire)[1:])] == [b"\x11PS\r", SCOPE]               # the recorded block, byte for byte, and no more
    expected = edit_setup(SCOPE, {17: bytes.fromhex("0001009999b1"), 27: bytes.fromhex("0001009999b1")})
    assert port.setup == expected
    meter.status()
    assert port.first_command_after_block_ack_s() >= 2.0
    assert meter.setup().raw == expected


@pytest.mark.parametrize("model", ["Fluke 124", "FLUKE 190-104", "", None])
def test_load_setup_refuses_other_model(meter, wire, saved, model):
    rewrite(saved, model=model)
    assert_refused(meter, wire, saved, "model|for a")


@pytest.mark.parametrize("firmware", ["V02.05", "v02.04", "", None])
def test_load_setup_refuses_other_firmware(meter, wire, saved, firmware):
    rewrite(saved, firmware=firmware)
    assert_refused(meter, wire, saved, "firmware")


def test_load_setup_refuses_when_the_meter_reports_no_firmware(meter, wire, saved):
    meter.firmware = ""                                 # an identity without a firmware field
    rewrite(saved, firmware="")
    assert_refused(meter, wire, saved, "firmware")


def test_load_setup_refuses_bad_checksum(meter, wire, saved):
    raw = bytearray(SCOPE)
    raw[6] ^= 0x01                                      # first data byte of the first node (id 120)
    with_raw(saved, bytes(raw))
    assert_refused(meter, wire, saved, "checksum mismatch in node 120")


def test_load_setup_refuses_checksum_preserving_edit(meter, wire, saved):
    raw = bytearray(SCOPE)
    raw[6] = (raw[6] + 1) & 0xff                        # the two data bytes of node 120
    raw[7] = (raw[7] - 1) & 0xff
    assert bytes(raw) != SCOPE and parse_setup(bytes(raw))      # the node checksum cannot see it
    rewrite(saved, raw_hex=bytes(raw).hex())            # the file's sha256 stays as saved
    assert_refused(meter, wire, saved, "sha256")


@pytest.mark.parametrize("value", [2, 0, "1", 1.0, True, None])
def test_load_setup_refuses_unknown_format(meter, wire, saved, value):
    rewrite(saved, format=value)
    assert_refused(meter, wire, saved, "format")


@pytest.mark.parametrize("key, reason", [("format", "format"), ("model", "for a"), ("firmware", "firmware"),
                                         ("raw_hex", "raw_hex"), ("sha256", "sha256")])
def test_load_setup_refuses_a_file_missing_a_key(meter, wire, saved, key, reason):
    data = contents(saved)
    del data[key]
    saved.write_text(json.dumps(data), encoding="utf-8")
    assert_refused(meter, wire, saved, reason)


@pytest.mark.parametrize("raw_hex", ["zz", "233", 1234, None, ["23", "30"]])
def test_load_setup_refuses_unreadable_raw_hex(meter, wire, saved, raw_hex):
    rewrite(saved, raw_hex=raw_hex)
    assert_refused(meter, wire, saved, "raw_hex")


@pytest.mark.parametrize("damage", [lambda raw: raw[:-10], lambda raw: raw[:-1], lambda raw: raw + b"\r",
                                    lambda raw: raw + b"RI\r", lambda raw: b""],
                         ids=["cut short", "no CR", "extra CR", "extra command", "empty"])
def test_load_setup_refuses_a_damaged_block_even_with_a_matching_sha256(meter, wire, saved, damage):
    with_raw(saved, damage(SCOPE))
    assert_refused(meter, wire, saved, "damaged")


@pytest.mark.parametrize("content", [b"", b"not json", b'{"format": 1', b"[1, 2]", b'"text"', SCOPE,
                                     b"\xff\xfe\x00"],
                         ids=["empty", "text", "cut short", "a list", "a string", "a bare block", "binary"])
def test_load_setup_refuses_a_file_that_is_not_a_setup_file(meter, wire, saved, content):
    saved.write_bytes(content)
    assert_refused(meter, wire, saved, "not a Fluke setup file")


def test_load_setup_of_a_missing_file_sends_nothing(meter, wire, tmp_path):
    with pytest.raises(FileNotFoundError):
        meter.load_setup(tmp_path / "absent.fluke-setup.json")
    assert wire == []


def test_an_empty_register_says_so(meter):
    # on the bench all ten empty registers answered QS n with acknowledge 2 and error word 0
    with pytest.raises(FlukeRejected, match="setup register 4 is empty") as e:
        meter.setup(4)
    assert (e.value.command, e.value.ack) == ("QS 4", 2) and "TrendPlot" not in str(e.value)


def test_a_register_refusal_with_another_error_word_is_not_called_empty(meter):
    port = port_of(meter)
    port.reject_next, port._error_word = [2], 8             # acknowledge 2, error word 8: the wrong state
    with pytest.raises(FlukeRejected) as e:
        meter.setup(4)
    assert "empty" not in str(e.value) and (e.value.ack, e.value.error_word) == (2, 8)
    assert "not valid in the meter's present state" in str(e.value)


def test_a_register_refusal_with_an_unreadable_error_word_may_be_empty(meter):
    port = port_of(meter)
    port.reject_next, port.replies["ST"] = [2], b"junk\r"   # the error word cannot be read
    with pytest.raises(FlukeRejected, match="may be empty") as e:
        meter.setup(4)
    assert (e.value.ack, e.value.error_word) == (2, None)


@pytest.mark.parametrize("ack", [1, 3])
def test_a_register_refusal_with_another_acknowledge_is_not_called_empty(meter, ack):
    port = port_of(meter)
    port.reject_next = [ack] * 4                            # a busy meter refuses every try
    with pytest.raises(FlukeRejected) as e:
        meter.setup(4)
    assert "empty" not in str(e.value) and e.value.ack == ack


def test_sim123_ps_bumps_nodes_17_and_27(meter):
    edited = edit_setup(SCOPE, {17: bytes.fromhex("0002009999b1")})
    meter._link.program_setup(edited)
    expected_nodes = {
        node.id: node.data
        for node in parse_setup(edited)
    }
    expected_nodes[17] = bytes.fromhex("0003009999b1")
    expected_nodes[27] = bytes.fromhex("0001009999b1")
    actual = {node.id: node.data for node in meter.setup().nodes}
    assert actual == expected_nodes
