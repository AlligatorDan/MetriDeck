"""The 199C replies recorded on the 2026-12-17 depth and replay bench (`fixtures/199c/README.md`): each decodes to
the sample count, format and sample spacing the bench saw, and the setups hold the nodes the bench wrote."""
from __future__ import annotations

from pathlib import Path

import pytest

from metrideck.instruments.fluke.codec import decode_admin, decode_samples, parse_setup, split_waveform

_FIXTURES = Path(__file__).parent / "fixtures" / "199c"


def fixture(name: str) -> bytes:
    return (_FIXTURES / name).read_bytes()


def nodes(raw: bytes) -> dict[int, bytes]:
    return {node.id: node.data for node in parse_setup(raw)}


@pytest.mark.parametrize("name, minmax, steps, x_res", [
    ("qw10_normal_200us.bin", False, 2400, 1e-6),
    ("qw20_normal_200us.bin", False, 2400, 1e-6),
    ("qw10_smooth_200us.bin", False, 2400, 1e-6),
    ("qw10_normal_100ns.bin", False, 3000, 4e-10),
    ("qw10_normal_200ns.bin", False, 1200, 2e-9),
    ("qw10_normal_10us.bin", False, 2400, 5e-8),
    ("qw10_partial_100ms.bin", False, 813, 5e-4),
    ("qw10_held_100ms.bin", False, 645, 5e-4),
    ("qw20_held_100ms.bin", False, 652, 5e-4),
    ("qw10_replay_100ms.bin", True, 300, 4e-3),
])
def test_recorded_depth_replies_decode_to_what_the_bench_saw(name, minmax, steps, x_res):
    admin_raw, sample_raw = split_waveform(fixture(name), framing="190", parts=("administration", "sample"))
    admin, block = decode_admin(admin_raw, framing="190"), decode_samples(sample_raw, framing="190")
    assert block.minmax is minmax and block.signed is (not minmax)
    assert block.values.size // (2 if minmax else 1) == steps
    assert admin.x_resolution == pytest.approx(x_res)


def test_recorded_depth_setups_hold_the_bench_nodes():
    assert nodes(fixture("qs_normal_200us.bin"))[35] == b"\x00"
    assert nodes(fixture("qs_normal_100ms.bin"))[111] == bytes.fromhex("0000000cff")    # 1.2 s screen
    assert nodes(fixture("qs_ontrigger_100ms.bin"))[105] == b"\x01\x00"
