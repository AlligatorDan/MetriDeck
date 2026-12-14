from __future__ import annotations

import pytest

pytest_plugins = ["pytester"]

# Modules that drive SerialLink under a simulated clock (SimClock) and assert exact
# link.py sleep durations or worst-case budgets.
_REAL_PAUSE_TESTS = frozenset({
    "test_link.py",
    "test_link_budgets.py",
    "test_f123.py",
    "test_f123_setup.py",
    "test_recorder.py",
})


@pytest.fixture(autouse=True)
def _no_fluke_link_pauses(request, monkeypatch):
    """Zero Fluke SerialLink hardware-pacing sleeps for simulated meters.

    Timing tests that use SimClock (`clock` fixture) keep the real constants so exact
    pause/settle/retry assertions stay intact, and individual tests remain free to
    override link constants (such as `_SETTLE_S`) locally after fixture setup.
    """
    if "clock" in request.fixturenames or request.path.name in _REAL_PAUSE_TESTS:
        return
    from metrideck.instruments.fluke import link as fluke_link

    for name in ("_PAUSE_S", "_CHAR_GAP_S", "_SETTLE_S", "_STATUS_PAUSE_S"):
        monkeypatch.setattr(fluke_link, name, 0.0)
    monkeypatch.setattr(fluke_link, "_RETRY_PAUSES_S", (0.0, 0.0, 0.0))
