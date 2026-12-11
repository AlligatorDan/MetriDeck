"""The logic of the settings hardware test (tests/hardware/test_hw_fluke_set.py), run against the
in-process 199C simulator - rulings R9-4..R9-11. The hardware test's own functions
(`tests/hardware/fluke_set_hw.py`, loaded by path exactly as a bench run would) run here, including its
real `open_session` - the tests inject an opener that returns the simulated meter, so the wrapper's own
gates (recording, AUTO, the as-found snapshot) are the ones a bench run goes through - and nothing here
touches a serial port.

Every test counts the `PS` commands the simulator receives; the recovery tests record the count at each
phase boundary and assert the setting PS, the recovery PS and the later-case PS separately (R9-11), with
no aggregate totals. The as-found setup is the simulator's own scope block with AUTO off (node 115 `00`,
the state a bench run requires), saved through `open_session`, so the verified restore has a real file to
put back.
"""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from freescope.errors import FlukeError
from freescope.instruments.fluke import link as link_module
from freescope.instruments.fluke import sim199c
from freescope.instruments.fluke.codec import edit_setup
from freescope.instruments.fluke.link import SerialLink
from freescope.instruments.fluke.profiles import PROFILE_199C
from freescope.instruments.fluke.scopemeter import writable_names
from freescope.instruments.fluke.sim123 import _Rejected, _WRONG_STATE
from freescope.instruments.fluke.setup_map_199c import WRITABLE_199C
from freescope.instruments.fluke.writable import WritableSetting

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
    can hand in (a subclass that refusals, tampering or a blind read-back are staged on)."""
    link = SerialLink(port.port, profile=PROFILE_199C, open_port=lambda *args, **kwargs: port)
    link.open(identify=True)
    return link


def _session(tmp_path, *, port=None) -> hw.Session:
    """A session through the hardware wrapper's own `open_session` with an injected opener (R9-8): the
    simulator stands in for the bench port. Node 115 is patched to `00` (AUTO off) before the opener runs -
    the state a bench run requires, since the 199C refuses an edited setup while AUTO is on."""
    port = port if port is not None else sim199c.FakeFluke199CPort(mode="scope")
    port.setup = edit_setup(port.setup, {115: b"\x00"})
    return hw.open_session("fluke199c", tmp_path, open_meter=lambda: hw._Fluke199C(_link_for(port)))


# ---- the simulator ports the failures are staged on ----------------------------------------------------------------

class _TamperingPort(sim199c.FakeFluke199CPort):
    """A 199C that answers a `PS` with a setup that differs from the block it was sent: the forced
    read-back mismatch a restore must fail on, naming the file, without uploading again (N1)."""

    def _receive_block(self, data: bytes) -> None:
        super()._receive_block(data)
        if self.setup is not None:
            self.setup = edit_setup(self.setup, {111: b"\x00\x00\x00\x64\xfc"})


class _BlindAfterPsPort(sim199c.FakeFluke199CPort):
    """A 199C whose `QS` right after a `PS` answers garbage once: the failure forced AFTER a real setting
    PS has landed (R9-8), while the recovery's own read-back still works."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.arm_blind = False
        self._blind_next_qs = False

    def _execute(self, name: str, argument: str) -> bytes:
        if name == "PS":
            self._blind_next_qs = self.arm_blind
            self.arm_blind = False                      # one-shot: only that one PS's read-back is blind
        if name == "QS" and self._blind_next_qs:
            self._blind_next_qs = False
            return b"garbage\r"
        return super()._execute(name, argument)


class _RefusingFirstPsPort(sim199c.FakeFluke199CPort):
    """A 199C that answers the first `PS` with acknowledge 2 - the driver's explicit refusal (R9-5.3) -
    and takes every command after it, so the restore's one retry succeeds."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.refuse_next_ps = True

    def _execute(self, name: str, argument: str) -> bytes:
        if name == "PS" and self.refuse_next_ps:
            self.refuse_next_ps = False
            raise _Rejected(2, _WRONG_STATE)
        return super()._execute(name, argument)


class _RefusingLaterPsPort(sim199c.FakeFluke199CPort):
    """A 199C that takes the first `PS` and refuses every `PS` after it with acknowledge 2: a real dirty
    write followed by recovery uploads the meter will not take (R9-8)."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.ps_seen = 0

    def _execute(self, name: str, argument: str) -> bytes:
        if name == "PS":
            self.ps_seen += 1
            if self.ps_seen > 1:
                raise _Rejected(2, _WRONG_STATE)
        return super()._execute(name, argument)


class _MalformedAckAfterBlockPort(sim199c.FakeFluke199CPort):
    """A 199C that takes the whole setup block and then answers it with a malformed acknowledge: the
    upload's own PS exchange fails, after the block was sent, with an error that is NOT a refusal
    (R9-11.2) - the wrapper must not retry it."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.garble_block_ack = True

    def _receive_block(self, data: bytes) -> None:
        super()._receive_block(data)
        if self.garble_block_ack and self._block is None:      # the block arrived whole in this chunk
            self.garble_block_ack = False
            self._output = self._output[:-2] + b"X\r"          # the block's "0\r" acknowledge, garbled
            self._unpaced = len(self._output)


def _counting_restore(monkeypatch) -> dict:
    """Records the simulator's PS count at the restore phase boundaries (R9-11.1): `start` is the count
    when the recovery begins, `recovery` is the PS the recovery itself sent, whatever its outcome."""
    phases: dict = {}
    real_restore = hw.restore

    def counting_restore(sess):
        phases["start"] = hw.ps_count(sess.meter)
        try:
            real_restore(sess)
        finally:
            phases["recovery"] = hw.ps_count(sess.meter) - phases["start"]

    monkeypatch.setattr(hw, "restore", counting_restore)
    return phases


# ---- the full pass and the plain restore ----------------------------------------------------------------------------

def test_full_pass_leaves_the_setup_byte_identical(tmp_path):
    """R9-4: a full pass over every 199C writable setting from a typical as-found setup leaves the
    simulated setup byte-identical to the as-found block, and the PS count is exactly what the cases did:
    two per written setting (the write and the set-back), one more per case whose dependent node moved."""
    session = _session(tmp_path)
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
    session = _session(tmp_path)
    session.meter.set_settings({"A probe": "100:1"}, session.backup_dir)      # a deliberate change
    before = hw.ps_count(session.meter)
    hw.restore(session)
    assert hw.ps_count(session.meter) - before == 1
    assert session.meter.setup().raw == hw.saved_block(session)


def test_restore_mismatch_fails_naming_the_file_without_a_second_upload(tmp_path):
    session = _session(tmp_path, port=_TamperingPort())
    before = hw.ps_count(session.meter)
    with pytest.raises(pytest.fail.Exception) as caught:
        hw.restore(session)
    assert str(session.as_found) in str(caught.value)
    assert hw.ps_count(session.meter) - before == 1          # N1: no second upload after a mismatch


def test_recording_blocks_the_restore_and_names_the_file(tmp_path):
    """R9-5.2: a recording meter is never written to. The as-found setup is saved while the meter is not
    recording (as `open_session` requires), a TrendPlot then starts during the run, and the restore fails
    naming the as-found file before any upload."""
    session = _session(tmp_path)
    session.meter._link._port.recording = True          # a TrendPlot starts during the run
    before = hw.ps_count(session.meter)
    with pytest.raises(pytest.fail.Exception) as caught:
        hw.restore(session)
    assert str(session.as_found) in str(caught.value)
    assert hw.ps_count(session.meter) - before == 0


# ---- R9-5: the restore boundary ------------------------------------------------------------------------------------

def test_unreadable_as_found_file_fails_before_any_traffic(tmp_path):
    """R9-5.1: the as-found file is read and validated FIRST - a damaged one fails at once with the
    "cannot restore ... unreadable" wording, and not one command reaches the meter."""
    session = _session(tmp_path)
    session.as_found.write_text("not a setup file", encoding="utf-8")
    port = session.meter._link._port
    seen = len(port.log)
    with pytest.raises(pytest.fail.Exception) as caught:
        hw.restore(session)
    message = str(caught.value)
    assert str(session.as_found) in message and "cannot restore" in message and "unreadable" in message
    assert len(port.log) == seen                        # no IS, no PS: the file is checked before any traffic


def test_upload_failure_is_not_retried_and_names_the_file(tmp_path):
    """R9-11.2: the fault is injected IN THE UPLOAD - the meter takes the whole block and then answers
    it with a malformed acknowledge, so the PS exchange itself fails after the block was sent with an
    error that is not a refusal. The wrapper must not retry it: exactly one PS, and the failure carries
    the as-found path and the original error."""
    session = _session(tmp_path, port=_MalformedAckAfterBlockPort())
    before = hw.ps_count(session.meter)
    with pytest.raises(pytest.fail.Exception) as caught:
        hw.restore(session)
    message = str(caught.value)
    assert str(session.as_found) in message
    assert "restore outcome uncertain" in message and "invalid acknowledge" in message
    assert caught.value.__cause__ is not None              # R9-9.2: chained to the ProtocolError
    assert hw.ps_count(session.meter) - before == 1        # no retry after a non-refusal


def test_as_found_file_with_a_bad_sha256_fails_before_any_traffic(tmp_path):
    """R9-11.3/R9-9.1: the driver's own validator checks the SHA-256 before any IS or PS: a file whose
    block does not match its hash fails at once, with 0 IS and 0 PS - no "restore outcome uncertain"
    after an upload that never started."""
    session = _session(tmp_path)
    saved = json.loads(session.as_found.read_text(encoding="utf-8"))
    saved["sha256"] = "0" * 64
    session.as_found.write_text(json.dumps(saved), encoding="utf-8")
    port = session.meter._link._port
    seen = len(port.log)
    with pytest.raises(pytest.fail.Exception) as caught:
        hw.restore(session)
    message = str(caught.value)
    assert str(session.as_found) in message and "sha256" in message
    assert caught.value.__cause__ is not None              # R9-9.2: chained to the driver's ValueError
    assert len(port.log) == seen                           # 0 IS, 0 PS


def test_keyboard_interrupt_during_restore_reports_the_path(tmp_path, capsys):
    """R9-11.3/R9-9.3: a Ctrl-C during the restore upload (the meter acknowledges the block, then the
    interrupt lands) writes "restore interrupted; as-found setup: <path>" to stderr, and the
    KeyboardInterrupt itself propagates unchanged."""
    port = sim199c.FakeFluke199CPort(mode="scope", interrupt_at_block_ack=True)
    session = _session(tmp_path, port=port)
    with pytest.raises(KeyboardInterrupt):
        hw.restore(session)
    assert str(session.as_found) in capsys.readouterr().err


def test_keyboard_interrupt_during_validation_reports_the_path(tmp_path, capsys, monkeypatch):
    """R9-9 residual: the one interrupt handler covers the validation too - a Ctrl-C raised while the
    as-found file is being validated propagates unchanged, stderr names the file, and the meter hears
    nothing (0 IS, 0 PS)."""
    session = _session(tmp_path)

    def interrupted(_path):
        raise KeyboardInterrupt

    monkeypatch.setattr(session.meter, "_read_setup_file", interrupted)
    port = session.meter._link._port
    seen = len(port.log)
    with pytest.raises(KeyboardInterrupt):
        hw.restore(session)
    assert str(session.as_found) in capsys.readouterr().err
    assert len(port.log) == seen                        # 0 IS, 0 PS


def test_explicit_ps_refusal_is_retried_once_after_a_fresh_is(tmp_path):
    """R9-5.3: the driver's explicit PS refusal (acknowledge 2) is the only retried error - once, after a
    fresh IS between the refused upload and the retry, and the retry succeeds."""
    session = _session(tmp_path, port=_RefusingFirstPsPort())
    before = hw.ps_count(session.meter)
    hw.restore(session)                                 # the retry takes the block: no failure
    log = hw.command_log(session.meter)
    ps_positions = [i for i, line in enumerate(log) if line.startswith("PS")]
    assert len(ps_positions) == 2                       # the refused upload and exactly one retry
    assert "IS" in log[ps_positions[0] + 1: ps_positions[1]]     # a fresh IS before the retry
    assert session.meter.setup().raw == hw.saved_block(session)


# ---- R9-10: the precheck skips only on SettingUnavailable, the driver's typed state refusal --------------

def test_reading_using_b_skips_with_the_drivers_text(tmp_path):
    """R9-10(a): `B` off while a reading uses input B skips - on `SettingUnavailable`, the driver's typed
    refusal - with the driver encoder's message verbatim, and no PS goes out."""
    port = sim199c.FakeFluke199CPort(mode="scope")
    port.setup = edit_setup(port.setup, {51: b"\x80\x02\x03\x01\x01"})     # reading 1 on, takes input B
    session = _session(tmp_path, port=port)
    before = hw.ps_count(session.meter)
    with pytest.raises(pytest.skip.Exception) as caught:
        hw.run_case_guarded(session, "B")
    assert str(caught.value) == "Reading 1 uses input B: move it to input A on the meter first"
    assert hw.ps_count(session.meter) - before == 0


def test_trigger_level_with_ext_source_skips_with_the_drivers_text(tmp_path):
    """R9-10(b): a trigger level while the trigger source is Ext skips with the driver encoder's message
    verbatim, and no PS goes out."""
    port = sim199c.FakeFluke199CPort(mode="scope")
    port.setup = edit_setup(port.setup, {102: b"\x02"})                    # trigger source Ext
    session = _session(tmp_path, port=port)
    before = hw.ps_count(session.meter)
    with pytest.raises(pytest.skip.Exception) as caught:
        hw.run_case_guarded(session, "Trigger level")
    assert str(caught.value) == "Trigger level cannot be set while Trigger source is Ext"
    assert hw.ps_count(session.meter) - before == 0


def test_range_on_an_unoffered_probe_skips_with_the_drivers_text(tmp_path):
    """R9-10(c): a range whose current probe is not one of the offered voltage probes skips with the
    driver parser's own message verbatim - not a summary of our own - and no PS goes out."""
    port = sim199c.FakeFluke199CPort(mode="scope")
    port.setup = edit_setup(port.setup, {11: b"\x7f"})                     # a probe code not offered
    session = _session(tmp_path, port=port)
    before = hw.ps_count(session.meter)
    with pytest.raises(pytest.skip.Exception) as caught:
        hw.run_case_guarded(session, "A range")
    assert str(caught.value) == "cannot set A range: A probe is 'unknown (0x7f)'"
    assert hw.ps_count(session.meter) - before == 0


def test_a_non_state_value_error_fails_the_case_not_skips(tmp_path, monkeypatch):
    """R9-6: an encoder ValueError that is not one of the three state refusals is a test FAILURE, with the
    driver's message, not a skip - and R9-7: no PS could have landed, so no recovery upload either."""
    session = _session(tmp_path)

    def broken_encode(text, nodes):
        raise ValueError("boom from the encoder")

    monkeypatch.setitem(WRITABLE_199C, "A coupling",
                        WritableSetting("A coupling", "choice", ("DC", "AC"), broken_encode))
    before = hw.ps_count(session.meter)
    with pytest.raises(pytest.fail.Exception) as caught:
        hw.run_case_guarded(session, "A coupling")
    assert "boom from the encoder" in str(caught.value)
    assert hw.ps_count(session.meter) - before == 0
    assert session.broken is None                    # R9-7: nothing was uploaded in recovery


# ---- R9-7: recovery only once set_settings has been entered ----------------------------------------------------------

def test_preflight_failure_uploads_nothing(tmp_path):
    """R9-7: a failure before the case entered `set_settings` (here: a decoded probe outside the verified
    choices, refused by the neighbour picker) fails the case without any recovery upload - 0 PS."""
    port = sim199c.FakeFluke199CPort(mode="scope")
    port.setup = edit_setup(port.setup, {11: b"\x7f"})                     # "A probe" decodes unknown
    session = _session(tmp_path, port=port)
    before = hw.ps_count(session.meter)
    with pytest.raises(pytest.fail.Exception) as caught:
        hw.run_case_guarded(session, "A probe")
    assert "not one of its verified choices" in str(caught.value)
    assert hw.ps_count(session.meter) - before == 0                        # no recovery upload
    assert session.broken is None


# ---- R9-8/N2: real dirty writes, recovery and later cases counted separately -----------------------------------------

def test_failed_case_with_a_landed_ps_is_recovered_before_the_next_case(tmp_path, monkeypatch):
    """R9-11.1/N2: a real setting PS lands on the simulator (the setup really changes), the failure is
    forced AFTER it - the read-back QS answers garbage - and the guarded runner answers it with the
    verified restore. Each phase is counted on its own: exactly one setting PS before the fault, exactly
    one recovery PS, the simulated setup byte-identical to as-found, and the next case runs normally with
    its own two PS."""
    port = _BlindAfterPsPort(mode="scope")
    session = _session(tmp_path, port=port)
    port.arm_blind = True                             # the QS after the next PS answers garbage once
    phases = _counting_restore(monkeypatch)
    before = hw.ps_count(session.meter)               # the pre-case boundary
    with pytest.raises(FlukeError, match="not verified"):
        hw.run_case_guarded(session, "A coupling")    # the write PS landed; the read-back failed
    assert phases["start"] - before == 1              # the setting phase: one PS, before the fault
    assert phases["recovery"] == 1                    # the recovery phase: exactly one PS
    assert session.meter.setup().raw == hw.saved_block(session)      # recovered before the next case
    assert session.broken is None
    later_before = hw.ps_count(session.meter)
    result = hw.run_case_guarded(session, "A range")                  # the later case, on its own
    assert result.setting == "A range"
    assert hw.ps_count(session.meter) - later_before == 2              # its write and its set-back
    assert session.meter.setup().raw == hw.saved_block(session)


def test_failed_recovery_marks_the_session_so_later_cases_skip(tmp_path, monkeypatch):
    """R9-11.1/N2: a real dirty write, then the recovery PS fails - the case fails naming the as-found
    path, the session is marked broken, and every later case sends 0 PS and skips with the "meter not
    restored" reason. Each phase is counted on its own."""
    port = _RefusingLaterPsPort(mode="scope")
    session = _session(tmp_path, port=port)
    phases = _counting_restore(monkeypatch)
    before = hw.ps_count(session.meter)               # the pre-case boundary
    with pytest.raises(pytest.fail.Exception) as caught:
        hw.run_case_guarded(session, "A coupling")
    message = str(caught.value)
    assert str(session.as_found) in message and "recovery restore failed" in message
    # the setting phase: the write PS landed, then the set-back was refused and retried once by the
    # driver (acknowledge 2, R4-5) - three PS; the recovery phase: both recovery uploads refused.
    assert phases["start"] - before == 3
    assert phases["recovery"] == 2
    assert session.meter.setup().raw != hw.saved_block(session)      # the dirty write was never undone
    assert session.broken is not None and str(session.as_found) in session.broken
    later_before = hw.ps_count(session.meter)
    with pytest.raises(pytest.skip.Exception) as skipped:
        hw.run_case_guarded(session, "A range")
    assert "meter was not restored" in str(skipped.value) and str(session.as_found) in str(skipped.value)
    assert hw.ps_count(session.meter) - later_before == 0          # later cases send nothing


# ---- I2: the off-grid present value skips without writing -------------------------------------------------------------

def test_off_grid_current_value_skips_without_writing(tmp_path):
    """R9-4/I2: a numeric present value the driver will not write (off grid) skips the case with that
    reason, and no PS goes out - the case could not set the value back, so it writes nothing."""
    port = sim199c.FakeFluke199CPort(mode="scope")
    port.setup = edit_setup(port.setup, {103: (25).to_bytes(2, "big", signed=True)})   # +0.10 div, off grid
    session = _session(tmp_path, port=port)
    before = hw.ps_count(session.meter)
    with pytest.raises(pytest.skip.Exception) as caught:
        hw.run_case_guarded(session, "Trigger level")
    assert "will not write" in str(caught.value)
    assert hw.ps_count(session.meter) - before == 0