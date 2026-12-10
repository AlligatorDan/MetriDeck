"""Tests against the real Fluke ScopeMeters that change settings: for every writable setting of a model with a
non-empty table, set another verified value, check the read-back, and set the original back. The whole file is
skipped unless a bench port env var names its port (per model: `FREESCOPE_HW_199C_PORT` for the 199C,
`FREESCOPE_FLUKE_PORT` for the 123), and like every hardware test it is deselected by default (run with
`-m hardware`). A model whose writable table is empty (today the 123, until its bench task fills it) skips
too, without its port.

Bench: the meter's optical cable on that port, in scope mode with AUTO off (on the 199C, `PS` of an edited
setup is refused while AUTO is on), and no TrendPlot recording (a `QM` or `QW` would end one, and `set_settings`
refuses a `PS` while one records). The test reads the meter's own blocker (`write_blocker`) and skips with its
words when AUTO is on.

    $env:FREESCOPE_HW_199C_PORT="COM6"; python -m pytest -m hardware tests/hardware/test_hw_fluke_set.py -v

The session, per model, in the table's order:
- `IS` (`status()`): a recording meter is skipped, nothing else is sent;
- `QS` (`write_blocker()`): the AUTO blocker skips the run with its message;
- `save_setup` to pytest's temp folder: the meter as found, loaded back (`load_setup`) at the end whatever
  happens, so a failed run still leaves the meter as it was;
- per writable setting: the present value from `settings()`, a different verified choice from
  `writable_choices` (its neighbour in the table's order), `set_settings` (its own backup under the temp
  folder, `PS`, `QS` read-back), the read-back checked, then the original set back and checked. A setting
  FreeScope refuses before sending (a `Trigger level` while the source is Ext, `B` off while a reading uses
  B) is noted and left as found; the meter's own refusals are not caught and fail the run.

Backups go to pytest's temp folder, never to the owner's captures folder. It never sends CM, DS, RI, GL, GR,
TA, SO, GD or a keypad command; the only commands are the guarded `IS`, `QS`, the `PS` of `set_settings`, and
the `PS` of `load_setup` and `save_setup`'s read.
"""
import os

import pytest

from freescope.instruments.fluke import Fluke123
from freescope.instruments.fluke.profiles import PROFILE_199C
from freescope.instruments.fluke.scopemeter import FlukeScopeMeter, writable_choices, writable_names

pytestmark = pytest.mark.hardware


class _Fluke199C(FlukeScopeMeter):
    """The 199C's open path: `open()` and `close()` as every other model's, with this model's profile."""

    PROFILE = PROFILE_199C
    MODEL = PROFILE_199C.display_name


_MODELS = (
    # (model id, meter class, the env var naming its bench port)
    ("fluke199c", _Fluke199C, "FREESCOPE_HW_199C_PORT"),
    ("fluke123", Fluke123, "FREESCOPE_FLUKE_PORT"),
)

if not any(os.environ.get(env_var) for _, _, env_var in _MODELS):
    pytest.skip("set FREESCOPE_HW_199C_PORT or FREESCOPE_FLUKE_PORT (for example COM6) to run the "
                "Fluke settings hardware test", allow_module_level=True)


def _params():
    """One parameter per model, skipped when its port env var is unset or its writable table is empty."""
    for model_id, meter_class, env_var in _MODELS:
        marks = []
        if not os.environ.get(env_var):
            marks.append(pytest.mark.skip(reason=f"set {env_var} (for example COM6) to run this on the meter"))
        if not writable_names(model_id):
            marks.append(pytest.mark.skip(reason=f"{model_id} has no writable settings table yet"))
        yield pytest.param((model_id, meter_class, env_var), id=model_id, marks=marks)


@pytest.mark.parametrize("case", list(_params()))
def test_hw_fluke_set_each_writable(case, tmp_path):
    """Every writable setting of the model is set to another verified value, read back, and set back; the
    setup saved at the start is loaded at the end, so the meter is left as found even on failure."""
    model_id, meter_class, env_var = case
    port = os.environ[env_var]

    meter = meter_class.open(port)
    try:
        if meter.status().recording:
            pytest.skip("a TrendPlot is recording on the meter: stop it on the meter, then rerun")
        blocker = meter.write_blocker()
        if blocker:
            pytest.skip(blocker)                    # AUTO is on: turn it off on the meter, then rerun

        as_found = meter.save_setup(tmp_path / "as-found")
        backup_dir = tmp_path / "setup-backups"
        try:
            settings = meter.settings()
            for name in writable_names(model_id):
                current = settings.get(name)
                available = writable_choices(model_id, settings).get(name, ())
                if current is None or current.lower() not in {c.lower() for c in available}:
                    print(f"{name}: left as found, its present value is not a verified choice ({current!r})")
                    continue
                others = [c for c in available if c.lower() != current.lower()]
                if not others:
                    print(f"{name}: left as found, it offers one verified value only")
                    continue
                target = others[0]                  # the neighbour in the table's order
                try:
                    result = meter.set_settings({name: target}, backup_dir)
                except ValueError as exc:
                    # FreeScope's own refusal before anything is sent (a Trigger level while the source is
                    # Ext, B off while a reading uses B): a bench-state limit, not a meter failure.
                    print(f"{name}: not sent, refused before the meter heard anything: {exc}")
                    continue
                assert result.settings.get(name) == target, (
                    f"{name} read back as {result.settings.get(name)!r}, not {target!r} (backup: {result.backup})")
                restored = meter.set_settings({name: current}, backup_dir)
                assert restored.settings.get(name) == current, (
                    f"{name} did not read back as its original {current!r} (backup: {restored.backup})")
                settings = restored.settings        # the choices depend on the probe and range read back
        finally:
            meter.load_setup(as_found)              # the meter is left as found, even on failure
    finally:
        meter.close()