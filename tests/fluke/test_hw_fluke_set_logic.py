"""The logic of the settings hardware test (tests/hardware/test_hw_fluke_set.py), run against the
in-process 199C simulator - ruling R9-4. The AttributeError in the teardown shipped because the hardware
file's code never ran; here the hardware test's own functions (`tests/hardware/fluke_set_hw.py`, loaded by
path exactly as a bench run would) run on a simulated meter, and nothing here touches a serial port.

Every test counts the `PS` commands the simulator receives. The as-found setup is the simulator's own scope
block with AUTO off (node 115 `00`, the state a bench run requires), saved through the driver's own
`save_setup`, so the verified restore has a real file to put back.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

from freescope.instruments.fluke import link as link_module
from freescope.instruments.fluke import sim199c
from freescope.instruments.fluke.codec import edit_setup
from freescope.instruments.fluke.link import SerialLink
from freescope.instruments.fluke.profiles import PROFILE_199C
from freescope.instruments.fluke.scopemeter import writable_names

HARDWARE_DIR = Path(__file__).resolve().parents[1] / "hardware"
_spec = importlib.util.spec_from_file_location("fluke_set_hw_logic_target", HARDWARE_DIR / "fluke_set_hw.py")
hw = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = hw          # dataclasses look their module up in sys.modules
_spec.loader.exec_module(hw)


@pytest.fixture(autouse=True)
def no_real_pacing(monkeypatch):
    """The simulated meter needs none of the real meter's wait times: the settle after a setup block, the
    pause after a line reply, the byte gaps. The logic tests count commands, not wall clock (R9-4)."""
    for name in ("_SETTLE_S", "_PAUSE_S", "_STATUS_PAUSE_S", "_CHAR_GAP_S"):
        monkeypatch.setattr(link_module, name, 0.0)


def _link_for(port):
    """An open `SerialLink` to this simulated port, as `sim199c.fake_link` builds - but with a port the test
    can hand in (a subclass that tampering or refusals are staged on)."""
    link = SerialLink(port.port, profile=PROFILE_199C, open_port=lambda *args, **kwargs: port)
    link.open(identify=True)
    return link


def _session(tmp_path, *, mode="scope", auto_off=False, port=None) -> hw.Session:
    """A session on a simulated 199C: the meter, its as-found setup saved through the driver, and the
    decoded settings as found. `auto_off` patches node 115 to `00` before the meter is opened - the state a
    bench run requires, since the 199C refuses an edited setup while AUTO is on."""
    port = port if port is not None else sim199c.FakeFluke199CPort(mode=mode)
    if auto_off:
        port.setup = edit_setup(port.setup, {115: b"\x00"})
    meter = hw._Fluke199C(_link_for(port))
    as_found = meter.save_setup(tmp_path / "as-found")
    return hw.Session(meter, "fluke199c", as_found, tmp_path / "setup-backups", meter.settings())


def test_full_pass_leaves_the_setup_byte_identical(tmp_path):
    """R9-4: a full pass over every 199C writable setting from a typical as-found setup leaves the
    simulated setup byte-identical to the as-found block, and the PS count is exactly what the cases did:
    two per written setting (the write and the set-back), one more per case whose dependent node moved."""
    session = _session(tmp_path, auto_off=True)
    before = hw.ps_count(session.meter)
    assert before >= 0
    results = []
    for name in writable_names("fluke199c"):
        results.append(hw.run_case_guarded(session, name))
    assert session.meter.setup().raw == hw.saved_block(session)
    expected = sum(2 + int(result.put_back) for result in results)
    assert hw.ps_count(session.meter) - before == expected
    assert len(results) == len(writable_names("fluke199c")), "a case skipped under an as-found state that allows every write"


def test_restore_uploads_once_and_verifies(tmp_path):
    """R9-4: teardown restore after a deliberate change uploads the as-found block once and verifies it -
    one PS, and the meter reads back byte-identical to the saved block."""
    session = _session(tmp_path, auto_off=True)
    session.meter.set_settings({"A probe": "100:1"}, session.backup_dir)      # a deliberate change
    before = hw.ps_count(session.meter)
    hw.restore(session)
    assert hw.ps_count(session.meter) - before == 1
    assert session.meter.setup().raw == hw.saved_block(session)


class _TamperingPort(sim199c.FakeFluke199CPort):
    """A 199C that answers a `PS` with a setup that differs from the block it was sent: the forced
    read-back mismatch a restore must fail on, naming the file, without uploading again (N1)."""

    def _receive_block(self, data: bytes) -> None:
        super()._receive_block(data)
        if self.setup is not None:
            self.setup = edit_setup(self.setup, {111: b"\x00\x00\x00\x64\xfc"})


def test_restore_mismatch_fails_naming_the_file_without_a_second_upload(tmp_path):
    session = _session(tmp_path, auto_off=True, port=_TamperingPort())
    before = hw.ps_count(session.meter)
    with pytest.raises(pytest.fail.Exception) as caught:
        hw.restore(session)
    assert str(session.as_found) in str(caught.value)
    assert hw.ps_count(session.meter) - before == 1          # N1: no second upload after a mismatch


def test_recording_blocks_the_restore_and_names_the_file(tmp_path):
    """R9-4/N1: a recording meter is never written to. The as-found setup is saved while the meter is not
    recording (as a bench run's session is), a TrendPlot then starts during the run, and the restore fails
    naming the as-found file before any upload."""
    session = _session(tmp_path, auto_off=True)
    session.meter._link._port.recording = True          # a TrendPlot starts during the run
    before = hw.ps_count(session.meter)
    with pytest.raises(pytest.fail.Exception) as caught:
        hw.restore(session)
    assert str(session.as_found) in str(caught.value)
    assert hw.ps_count(session.meter) - before == 0


def test_off_grid_current_value_skips_without_writing(tmp_path):
    """R9-4/I2: a numeric present value the driver will not write (off grid) skips the case with that
    reason, and no PS goes out - the case could not set the value back, so it writes nothing."""
    session = _session(tmp_path, auto_off=True)
    port = session.meter._link._port
    port.setup = edit_setup(port.setup, {103: (25).to_bytes(2, "big", signed=True)})   # +0.10 div, off grid
    before = hw.ps_count(session.meter)
    with pytest.raises(pytest.skip.Exception) as caught:
        hw.run_case_guarded(session, "Trigger level")
    assert "will not write" in str(caught.value)
    assert hw.ps_count(session.meter) - before == 0


def test_failed_case_is_restored_before_the_next_case(tmp_path):
    """R9-4/N2: a case that fails after a PS may have landed is answered with the verified restore, so the
    next case starts from the as-found setup; the failure itself is re-raised."""
    session = _session(tmp_path, auto_off=True)
    calls = []
    real_set = session.meter.set_settings

    def flaky(changes, backup_dir):
        calls.append(changes)
        if len(calls) == 1:
            raise RuntimeError("the write failed after the meter had it")
        return real_set(changes, backup_dir)

    session.meter.set_settings = flaky
    with pytest.raises(RuntimeError, match="after the meter had it"):
        hw.run_case_guarded(session, "A coupling")
    assert session.meter.setup().raw == hw.saved_block(session)      # recovered before the next case
    session.meter.set_settings = real_set
    result = hw.run_case_guarded(session, "A coupling")               # the next case runs normally
    assert result.setting == "A coupling"
    assert session.meter.setup().raw == hw.saved_block(session)


def test_failed_recovery_marks_the_session_so_later_cases_skip(tmp_path):
    """R9-4/N2: when the recovery restore itself fails, every later case for that meter skips with where
    the as-found setup is, and nothing more is written to the meter."""
    session = _session(tmp_path, auto_off=True)
    calls = []
    real_set = session.meter.set_settings

    def broken_recovery(changes, backup_dir):
        calls.append(changes)
        if len(calls) == 1:
            raise RuntimeError("the write failed after the meter had it")
        return real_set(changes, backup_dir)

    session.meter.set_settings = broken_recovery
    session.as_found.write_text("not a setup file", encoding="utf-8")     # the recovery cannot load it
    with pytest.raises(RuntimeError):
        hw.run_case_guarded(session, "A coupling")
    assert session.broken is not None
    assert str(session.as_found) in session.broken
    before = hw.ps_count(session.meter)
    with pytest.raises(pytest.skip.Exception) as caught:
        hw.run_case_guarded(session, "A range")
    assert str(session.as_found) in str(caught.value)
    assert hw.ps_count(session.meter) - before == 0                      # nothing more is written