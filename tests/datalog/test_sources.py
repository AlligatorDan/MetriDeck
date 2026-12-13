"""`HantekSource` and `FlukeSource`: readings, reasons, settings snapshots and available captures."""
import contextlib

import pytest

from metrideck.datalog.sources import FlukeSource, HantekSource, capture_available
from metrideck.instruments.fluke import Fluke123
from metrideck.instruments.fluke.codec import parse_setup
from metrideck.instruments.fluke.setup_map_123 import active_channels
from metrideck.scope import Scope
from metrideck.waveform import Capture

NO_READING = "no reading (meter shows none or the field is not displayed)"


def rebuild(raw: bytes, edits: dict | None = None) -> bytes:
    """The QS block `raw` with node data replaced (id to bytes); node checksums fixed."""
    out = bytearray(b"#0")
    for node in parse_setup(raw):
        data = (edits or {}).get(node.id, node.data)
        out += bytes([0xA0 if node.last else 0x20, node.id]) + len(data).to_bytes(2, "big")
        out += data + bytes([sum(data) & 0xff])
    return bytes(out) + b"\r"


def port_of(meter: Fluke123):
    return meter._link._port


@pytest.fixture
def meter():
    with Fluke123.open(None, fake=True) as model:
        yield model


@pytest.fixture
def scope():
    s = Scope.open(fake=True)
    try:
        yield s
    finally:
        s.close()


# ---- the one active-channels rule --------------------------------------------------------------------------

def test_active_channels_is_one_rule():
    from metrideck.desk import fluke_worker
    assert fluke_worker.active_channels is active_channels
    assert active_channels({"A": "on", "B": "on"}) == "AB"
    assert active_channels({"A": "on", "B": "off"}) == "A"
    assert active_channels({"A": "off", "B": "on"}) == "B"
    assert active_channels({"A": "off", "B": "off"}) == ""
    assert active_channels({}) == "AB"          # nothing said about them: both are on as far as we know


# ---- FlukeSource -------------------------------------------------------------------------------------------

def test_fluke_source_reads_and_snapshot(meter):
    src = FlukeSource(meter, "fluke123")
    assert src.id == "fluke123" and src.model == "fluke123"
    assert src.identity() == meter.identity
    assert src.units(["A.main", "A.max_time"]) == {"A.main": None, "A.max_time": "s"}

    values = src.read(["A.main", "A.max"])      # the sim shows no statistics in scope mode
    assert values["A.main"] == (pytest.approx(0.361), None)
    assert values["A.max"] == (None, NO_READING)

    snap = src.snapshot()
    assert snap["A"] == "on" and snap["B"] == "on"
    assert snap["setup text"]
    assert snap["setup node 120"] == "0000"     # every raw QS node, as hex, is in the snapshot
    for node in parse_setup(port_of(meter).setup):
        assert snap[f"setup node {node.id}"] == node.data.hex()

    with src.hold(0.5) as held:                 # a hold is just the meter's own
        assert held is None


def test_fluke_snapshot_detects_unmapped_node_change(meter):
    src = FlukeSource(meter, "fluke123")
    before = src.snapshot()
    port_of(meter).setup = rebuild(port_of(meter).setup, {120: b"\x01\x00"})   # one byte, unmapped node
    after = src.snapshot()
    changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    assert changed == {"setup node 120"}        # the diff names exactly that node id
    assert after["setup node 120"] == "0100"


def test_fluke_capture_a_only_when_b_off(meter):
    port = port_of(meter)
    port.setup = rebuild(port.setup, {20: b"\x00"})              # B off, per its QS node
    capture, settings = capture_available(meter)
    assert sorted(capture.traces) == [1]                          # A is trace channel 1; B never asked
    assert settings["B"] == "off"
    assert any(line == "QW 11" for line in port.log)
    assert not any(line.startswith("QW 21") for line in port.log)


def test_fluke_capture_ab_when_both_on(meter):
    capture, _ = capture_available(meter)
    assert sorted(capture.traces) == [1, 2]


def test_fluke_capture_refuses_when_both_off(meter):
    port = port_of(meter)
    port.setup = rebuild(port.setup, {10: b"\x00", 20: b"\x00"})
    with pytest.raises(ValueError, match="off"):
        capture_available(meter)


# ---- HantekSource ------------------------------------------------------------------------------------------

def test_hantek_source_channel_isolation(scope):
    src = HantekSource(scope)                    # the fake starts with CH1 on, CH2 off
    assert src.id == "hantek" and src.model == "dso2d15"
    assert "DSO2D15" in src.identity()
    assert src.units(["ch1.freq", "ch1.vpp"]) == {"ch1.freq": "Hz", "ch1.vpp": "V"}

    values = src.read(["ch1.freq", "ch1.vpp", "ch2.freq"])
    assert values["ch1.freq"][0] is not None and values["ch1.freq"][1] is None
    assert values["ch1.vpp"][0] is not None and values["ch1.vpp"][1] is None
    # one channel failing leaves only its cells empty, with the exception's text as the reason
    assert values["ch2.freq"][0] is None
    assert values["ch2.freq"][1] == "CH2 is off; enable it before measuring"

    with src.hold(0.5):                          # direct/fake: a null context
        pass


class StubScope:
    """Enough of `Scope` for `read`: a `measure` that answers fixed values."""

    through_service = False

    def __init__(self, values: dict):
        self._values = values
        self.queries: list[tuple] = []

    def measure(self, channel, *items, invalid="raise", timeout_s=5.0):
        self.queries.append((channel, items, invalid))
        return {item: self._values.get(item) for item in items}


def test_hantek_none_gets_reason():
    src = HantekSource(StubScope({"freq": None, "vpp": 2.0}))
    values = src.read(["ch1.freq", "ch1.vpp"])
    assert values["ch1.freq"] == (None, "no valid measurement (no signal or clipped)")
    assert values["ch1.vpp"] == (2.0, None)
    assert all(call[2] == "none" for call in src._scope.queries)   # never raises on a bad reading


def test_hantek_snapshot_read_only(scope):
    fake = scope.transport
    before = list(fake.log)
    snap = HantekSource(scope).snapshot()
    assert all(cmd.strip().endswith("?") for cmd in fake.log[len(before):])   # queries only, never a write
    assert snap["CH1 enabled"] == "on"
    assert "CH2 enabled" not in snap                       # only enabled channels
    for key in ("CH1 scale", "CH1 offset", "CH1 coupling", "CH1 probe", "CH1 bandwidth limit",
                "CH1 invert", "timebase scale", "timebase position", "acquire mode", "acquire depth",
                "trigger type", "trigger source", "trigger level", "trigger slope", "trigger sweep"):
        assert key in snap, key
    assert snap["CH1 bandwidth limit"] == "off"
    assert snap["CH1 coupling"] == "DC"
    assert snap["acquire depth"] == "4000"
    assert snap["trigger type"] == "edge"
    assert snap["trigger sweep"] == "auto"
    assert not any(k in snap for k in ("trigger status", "running"))   # never a live status field


def test_hantek_snapshot_uses_the_scope_depth_getter(scope, monkeypatch):
    """The depth is read through `Scope`'s own getter for `:ACQuire:POINts?`, not a second copy of
    that query and its parsing, and the getter is part of the public acquire group."""
    assert scope.acquire.depth == 4000                 # the query-only getter, now public
    monkeypatch.setattr(scope, "_depth", lambda: 12345)
    snap = HantekSource(scope).snapshot()
    assert snap["acquire depth"] == "12345"


def test_hantek_capture_is_the_pair(scope):
    src = HantekSource(scope)
    capture, settings = src.capture()
    assert isinstance(capture, Capture)
    assert settings["CH1 enabled"] == "on"


def test_hantek_hold_goes_to_the_transport_when_through_service():
    calls = []

    class ThroughService(StubScope):
        through_service = True

        class _T:
            def hold(self, wait_s):
                calls.append(wait_s)
                return contextlib.nullcontext()

        transport = _T()

    src = HantekSource(ThroughService({}))
    with src.hold(0.25):
        pass
    assert calls == [0.25]
