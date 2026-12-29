"""Every recorded waveform is decoded a second time by a decoder written from the manual alone, and every range and
timebase that can be set reads back as what was asked for."""
from __future__ import annotations

import struct
from pathlib import Path

import numpy as np
import pytest

from metrideck.instruments.fluke import codec, setup_map_123, setup_map_190, setup_map_199c, writable

FIXTURES = Path(__file__).parent / "fixtures"
SIM_123 = Path(codec.__file__).parent / "sim_data" / "123"
WAVES = [("123", p) for p in sorted(SIM_123.glob("qw*.bin"))] + [
    ("190", p) for folder in ("190", "190-202", "199c") for p in sorted((FIXTURES / folder).glob("qw*.bin"))]


# ---- a decoder that shares nothing with the program's --------------------------------------------------------------------
def _float3(b: bytes) -> float:
    return struct.unpack(">h", b[:2])[0] * 10.0 ** struct.unpack(">b", b[2:3])[0]


def _block(data: bytes, length_format: str) -> tuple[bytes, bytes]:
    """#0, one header byte, the length, the data and the sum of its bytes; and what follows."""
    assert data[:2] == b"#0"
    start = 3 + struct.calcsize(length_format)
    n = struct.unpack(length_format, data[3:start])[0]
    body = data[start:start + n]
    assert len(body) == n and sum(body) & 0xFF == data[start + n]
    return body, data[start + n + 1:]


def _by_the_manual(raw: bytes, model: str) -> tuple[dict, tuple | None, np.ndarray | None]:
    admin, rest = _block(raw, ">H")
    y_zero = 5 if model == "123" else 15
    names = ("y_zero", "x_zero", "y_resolution", "x_resolution")
    numbers = {name: _float3(admin[y_zero + 3 * i:]) for i, name in enumerate(names)}
    if rest == b"\r":
        return numbers, None, None
    assert rest[:1] == b","
    body, end = _block(rest[1:], ">H" if model == "123" else ">I")
    assert end == b"\r"
    signed, combination, width = bool(body[0] & 0x80), (body[0] >> 4) & 7, body[0] & 7

    def integers(at: int, n: int) -> list[int]:
        return [int.from_bytes(body[at + i * width:at + (i + 1) * width], "big", signed=signed) for i in range(n)]
    count_at = 1 + 3 * width
    count = struct.unpack(">H", body[count_at:count_at + 2])[0] * {0: 1, 4: 2, 6: 3}[combination]
    return numbers, tuple(integers(1, 3)), np.array(integers(count_at + 2, count))


@pytest.mark.parametrize("model, path", WAVES, ids=[f"{p.parent.name}-{p.stem}" for _m, p in WAVES])
def test_a_recorded_waveform_reads_the_same_with_both_decoders(model, path):
    raw = path.read_bytes()
    numbers, markers, values = _by_the_manual(raw, model)
    parts = {} if values is not None else {"parts": ("administration",)}
    admin_bytes, sample_bytes = codec.split_waveform(raw, framing=model, **parts)
    admin = codec.decode_admin(admin_bytes, framing=model)
    assert {name: getattr(admin, name) for name in numbers} == pytest.approx(numbers)
    if values is not None:
        block = codec.decode_samples(sample_bytes, framing=model, trend=admin.is_trend)
        assert (block.overload, block.underload, block.invalid) == markers
        np.testing.assert_array_equal(block.values, values)


# ---- every setting -----------------------------------------------------------------------------------------------------
MODELS = {"123": (setup_map_123, setup_map_123.WRITABLE_123, SIM_123 / "qs_scope.bin"),
          "199C": (setup_map_199c, setup_map_199c.WRITABLE_199C, FIXTURES / "199c" / "qs_normal_200us.bin"),
          "190-202": (setup_map_190, setup_map_190.WRITABLE_190, FIXTURES / "190-202" / "qs_scope.bin")}


@pytest.mark.parametrize("model", MODELS)
def test_every_timebase_reads_back(model):
    module, settings, path = MODELS[model]
    raw = path.read_bytes()
    nodes = {n.id: n.data for n in codec.parse_setup(raw)}
    for value in settings["Timebase"].values:
        after = module.decode_settings(codec.edit_setup(raw, settings["Timebase"].encode(value, nodes)))
        assert after["Timebase"] == value


@pytest.mark.parametrize("model", MODELS)
def test_every_range_with_every_probe_reads_back(model):
    module, settings, path = MODELS[model]
    raw = path.read_bytes()
    seen = 0
    for probe in settings["A probe"].values:
        nodes = {n.id: n.data for n in codec.parse_setup(raw)}
        nodes.update(settings["A probe"].encode(probe, nodes))
        with_probe = codec.edit_setup(raw, {n.id: nodes[n.id] for n in codec.parse_setup(raw)})
        for value in writable.choices(settings["A range"], module.decode_settings(with_probe)):
            after = module.decode_settings(codec.edit_setup(with_probe, settings["A range"].encode(value, nodes)))
            assert after["A range"] == value, f"with the probe {probe}"
            seen += 1
    assert seen >= len(settings["A probe"].values) * 5
