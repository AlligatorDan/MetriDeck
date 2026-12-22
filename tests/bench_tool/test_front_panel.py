"""The step in which a person presses ON at the front panel right after an OFF."""
from __future__ import annotations

import threading

import pytest

from .helpers import run


@pytest.mark.parametrize("ignored,late,said", [(0, 0.0, True), (4, 0.0, False), (0, 4.0, True), (0, None, None)])
def test_a_press_right_after_an_off(tool, bench, ignored, late, said):
    """Z14: seen on in time, it has to go off again; seen on late, it stays on; not seen at all, nothing is proved."""
    b = bench()
    press, times = b.sim.press, []

    def pressed(ch, on):
        times.append(ch)
        if len(times) < 2:
            return press(ch, on)
        if ignored:
            b.sim.ignore("OUTPut CH1,OFF", ignored)
        if late is not None:
            threading.Timer(late, press, (ch, on)).start()
        return None
    b.sim.press = pressed
    code, results = run(tool, b, "front_panel")
    [check] = [c for c in results["front_panel"]["checks"] if c["what"].startswith("a press")]
    assert check["ok"] is said and code == (0 if said else 1), check
