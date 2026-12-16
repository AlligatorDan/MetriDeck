"""Tests for Fluke FBRLE2D color screen dumps (codec, PNG output, and block-transfer link)."""
from __future__ import annotations

import struct
import zlib
from pathlib import Path

import numpy as np
import pytest

from metrideck.errors import ProtocolError
from metrideck.instruments.fluke.codec import decode_fbrle2d, png_bytes
from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter
from metrideck.instruments.fluke.sim190 import fake_link

FIXTURE = Path(__file__).parent / "fixtures" / "190-202" / "qp_fbrle2d.bin"


def _png_ihdr(data: bytes) -> tuple[int, int, int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    length = struct.unpack(">I", data[8:12])[0]
    assert data[12:16] == b"IHDR" and length == 13
    width, height, bit_depth, color_type = struct.unpack(">IIBB", data[16:26])
    return width, height, bit_depth, color_type


def test_decode_real_190_202_fbrle2d_fixture():
    raw = FIXTURE.read_bytes()
    img = decode_fbrle2d(raw, 320, 240)
    assert img.shape == (240, 320, 3)
    assert img.dtype == np.uint8
    # Top bar is grey (119, 119, 119); trace area has blue (0, 0, 255) and red (255, 0, 0)
    assert tuple(int(c) for c in img[0, 0]) == (119, 119, 119)
    assert bool(((img[:, :, 0] == 0) & (img[:, :, 1] == 0) & (img[:, :, 2] == 255)).any())
    assert bool(((img[:, :, 0] == 255) & (img[:, :, 1] == 0) & (img[:, :, 2] == 0)).any())


def test_png_bytes_encodes_rgb_color_image():
    img = decode_fbrle2d(FIXTURE.read_bytes(), 320, 240)
    encoded = png_bytes(img)
    assert _png_ihdr(encoded) == (320, 240, 8, 2)
    # Decompress IDAT and confirm exact scanline byte length (240 rows * (1 filter + 320 * 3))
    idat_at = encoded.index(b"IDAT")
    idat_len = struct.unpack(">I", encoded[idat_at - 4:idat_at])[0]
    scanlines = zlib.decompress(encoded[idat_at + 4:idat_at + 4 + idat_len])
    assert len(scanlines) == 240 * (1 + 320 * 3)


def test_decode_fbrle2d_rejects_bad_magic_and_truncated_stream():
    with pytest.raises(ProtocolError, match="invalid header"):
        decode_fbrle2d(b"NOTFBRLE" + b"\x00" * 600)
    raw = FIXTURE.read_bytes()
    with pytest.raises(ProtocolError, match="decoded .* pixels, expected|truncated"):
        decode_fbrle2d(raw[:-20], 320, 240)


def test_190_2ch_screenshot_roundtrip_over_block_transfer(tmp_path):
    with FlukeScopeMeter(fake_link(model="fluke190-2ch")) as meter:
        img = meter.screenshot()
        assert img.shape == (240, 320, 3) and img.dtype == np.uint8
        out = meter.save_screenshot(tmp_path / "screen_190")
        assert out.suffix == ".png"
        assert _png_ihdr(out.read_bytes()) == (320, 240, 8, 2)
