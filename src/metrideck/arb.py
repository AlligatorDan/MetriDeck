"""Arbitrary-waveform tables for the built-in generator (`:DDS:ARB:DAC16:BIN`).

The scope takes exactly 4096 12-bit codes (0..4095) per slot, one period, as uint16 little-endian.
Any other length hangs the scope's USB until it is power-cycled (docs/hardware-notes.md section 9),
so every upload goes through `arb_block`, which refuses anything else.
"""
from __future__ import annotations

import numpy as np

ARB_POINTS = 4096
ARB_MAX_CODE = 4095
ARB_HEADER = b":DDS:ARB:DAC16:BIN #"


def arb_codes(samples) -> np.ndarray:
    """One period of samples in -1..1 (any length >= 2) -> 4096 generator codes.

    -1 is the bottom of the generator's amplitude, +1 the top, 0 the middle (before offset).
    Shorter or longer inputs are linearly resampled around the period.
    """
    x = np.asarray(samples, dtype=float)
    if x.ndim != 1:
        raise ValueError(f"arbitrary waveform must be a 1-D list of samples, got shape {x.shape}")
    if len(x) < 2:
        raise ValueError("arbitrary waveform needs at least 2 samples")
    if not np.all(np.isfinite(x)):
        raise ValueError("arbitrary waveform contains NaN or infinite samples")
    if x.min() < -1 or x.max() > 1:
        raise ValueError(f"arbitrary waveform samples must be in -1..1, got {x.min():g}..{x.max():g}")
    n = len(x)
    if n != ARB_POINTS:
        pos = np.arange(ARB_POINTS) * n / ARB_POINTS
        x = np.interp(pos, np.arange(n), x, period=n)
    return np.round((x + 1) / 2 * ARB_MAX_CODE).astype(np.uint16)


def arb_block(codes) -> bytes:
    """The complete upload command for 4096 codes. Raises ValueError for anything that could hang the scope."""
    c = np.asarray(codes)
    if c.ndim != 1 or len(c) != ARB_POINTS:
        raise ValueError(f"arbitrary waveform must be exactly {ARB_POINTS} codes, got shape {c.shape}")
    if not np.issubdtype(c.dtype, np.integer) and not (np.issubdtype(c.dtype, np.floating) and np.all(c == np.round(c))):
        raise ValueError("arbitrary waveform codes must be whole numbers (arb_codes() turns samples of -1..1 into codes)")
    if c.min() < 0 or c.max() > ARB_MAX_CODE:
        raise ValueError(f"arbitrary waveform codes must be 0..{ARB_MAX_CODE}, got {c.min()}..{c.max()}")
    payload = c.astype("<u2").tobytes()
    size = str(len(payload)).encode()
    return ARB_HEADER + str(len(size)).encode() + size + payload
