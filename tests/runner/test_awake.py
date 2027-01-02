from __future__ import annotations

import sys

import pytest

from metrideck.runner.awake import awake


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows is asked")
def test_windows_gets_back_what_was_asked_before():
    import ctypes

    ask = ctypes.windll.kernel32.SetThreadExecutionState
    ask.restype, ask.argtypes = ctypes.c_uint32, [ctypes.c_uint32]
    before = ask(0x80000000)
    with awake():
        assert ask(0x80000001) & 1                          # (it says what was in force until now)
    assert ask(before | 0x80000000) & 1 == before & 1


def test_an_error_goes_through():
    with pytest.raises(ValueError, match="mine"), awake():
        raise ValueError("mine")
