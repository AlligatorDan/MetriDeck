"""Tests against the real Fluke ScopeMeters that change settings: one test per writable setting of each model
with a non-empty table. Each case reads the present value, sets a neighbouring verified value, checks the
read-back, sets the original back, and puts back anything a dependent node moved; the model's session restores
the setup saved as found at the start and verifies it, so the meter is left as it was.

The file is skipped unless a bench port env var names its port (per model: `FREESCOPE_HW_199C_PORT` for the
199C, `FREESCOPE_FLUKE_PORT` for the 123), and like every hardware test it is deselected by default. A model
whose port env var is unset or whose writable table is empty (today the 123, until its bench task fills it)
skips with its reason.

Bench: the meter's optical cable on that port, in scope mode with AUTO off (on the 199C, `PS` of an edited
setup is refused while AUTO is on), and no TrendPlot recording. Run with `-v -rs`: a skipped case means the
meter's as-found state made that setting unavailable (the driver's own reason is the skip reason - a trigger
level while the source is Ext, a `B` off while a reading uses B, a range whose probe is not a voltage ratio),
and every other refusal or mismatch is a failure.

    $env:FREESCOPE_HW_199C_PORT="COM6"; python -m pytest -m hardware tests/hardware/test_hw_fluke_set.py -v -rs

Per model, the session fixture opens the meter, skips when a TrendPlot is recording or AUTO is on (with the
meter's own words), saves the setup as found to pytest's temp folder, and at teardown restores it with the
verified restore - nothing is written while a TrendPlot records (the check runs before every upload), a
refused upload is retried once, the read-back is compared node by node with the saved block ignoring the
documented dependent nodes, and a failure names the as-found file. The meter closes in a finally either way.

The case, the neighbour picker and the restore are the plain functions of `fluke_set_hw.py` next to this
file, which `tests/fluke/test_hw_fluke_set_logic.py` drives against the in-process 199C simulator in the
normal suite (ruling R9-4): a failed case is answered with the same verified restore before the next case
writes, and a recovery that fails marks the session so every later case skips with where the as-found setup
is. Backups go to pytest's temp folder, never to the owner's captures folder. The settings traffic is the
guarded `IS`, `QS`, the `PS` of `set_settings` and the `PS` of `load_setup`, on top of the connection and
error-handling exchanges every session makes (identify and baud change on open and close, `ST` after a
refusal). It never sends CM, DS, RI, GL, GR, TA, SO, GD, RS, AT or a keypad command.
"""
import os

import pytest

from fluke_set_hw import MODELS, open_session, restore, run_case_guarded

pytestmark = pytest.mark.hardware

if not any(os.environ.get(entry[1]) for entry in MODELS.values()):
    pytest.skip("set FREESCOPE_HW_199C_PORT or FREESCOPE_FLUKE_PORT (for example COM6) to run the "
                "Fluke settings hardware test", allow_module_level=True)

_CASES = [(model_id, name) for model_id, entry in MODELS.items() for name in entry[2]]


@pytest.fixture(scope="module")
def sessions(tmp_path_factory):
    """One open meter per model, opened on first use and restored and closed at the end of the module."""
    opened: dict[str, object] = {}

    def get(model_id: str):
        if model_id in opened:
            return opened[model_id]
        session = open_session(model_id, tmp_path_factory.mktemp(f"fluke-{model_id}"))
        opened[model_id] = session
        return session

    yield get

    for session in opened.values():
        try:
            restore(session)
        finally:
            session.meter.close()


@pytest.mark.parametrize("model_id,setting", _CASES, ids=[f"{model_id}-{name}" for model_id, name in _CASES])
def test_hw_fluke_set_each_writable(sessions, model_id, setting):
    """One writable setting: write a neighbouring verified value, check the read-back, set the original
    back, and leave the meter's whole decoded settings as found (a dependent node moved is set back too)."""
    run_case_guarded(sessions.get(model_id), setting)