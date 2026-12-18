"""The simulated Fluke 199C (`sim199c.py`): every reply is compared with the recorded fixture it comes from, and
the TrendPlot recording rule is checked on both the answered and the refused commands."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from metrideck.errors import FlukeRejected
from metrideck.instruments.fluke.codec import SetupNode, build_setup, edit_setup, parse_setup
from metrideck.instruments.fluke.link import Reply
from metrideck.instruments.fluke.profiles import PROFILE_199C
from metrideck.instruments.fluke.sim199c import fake_link

_FIXTURES = Path(__file__).parent / "fixtures" / "199c"

HOLD_STATUS = b"12616"           # IS: in HOLD (bit 256), not recording
RECORDING_STATUS = b"12364"      # IS: TrendPlot recording (bit 4)
NORMAL_STATUS = b"12360"


@pytest.fixture(autouse=True)
def no_pacing(monkeypatch):
    """The link paces its characters and waits out a meter's settling with `time.sleep`: no test needs the wait."""
    monkeypatch.setattr(time, "sleep", lambda seconds: None)


def fixture(name: str) -> bytes:
    return (_FIXTURES / name).read_bytes()


def admin_block(whole: bytes) -> bytes:
    """The administration block of a `QW` reply: `#0`, the block header, a 2-byte length, the body and its check
    sum. The reply's CR comes after it in the admin-only reply, so it is added here."""
    length = 6 + int.from_bytes(whole[3:5], "big")
    assert whole[length:length + 1] == b","          # the sample block follows the comma
    return whole[:length] + b"\r"


# ---- the answers, compared with the recorded replies -----------------------------------------------------

def test_fixtures_and_simulator_copies_are_identical():
    sim_dir = Path(__file__).parents[2] / "src" / "metrideck" / "instruments" / "fluke" / "sim_data" / "199c"
    names = sorted(path.name for path in _FIXTURES.glob("*.bin"))
    assert names and names == sorted(path.name for path in sim_dir.glob("*.bin"))
    for name in names:
        assert (sim_dir / name).read_bytes() == fixture(name), name


def test_identity_is_the_recorded_id_and_the_profile_is_199c():
    link = fake_link()
    assert link.profile is PROFILE_199C
    assert link.identity == fixture("id.bin").rstrip(b"\r").decode("ascii")
    assert link.exchange("ID", Reply.LINE) == fixture("id.bin").rstrip(b"\r")


@pytest.mark.parametrize("command, reply, expected", [
    pytest.param("CV", Reply.LINE, b"1993.0", id="CV"),
    pytest.param("QS", Reply.SETUP, fixture("qs_scope_200us.bin"), id="QS"),
    pytest.param("QS 0", Reply.SETUP, fixture("qs_scope_200us.bin"), id="QS_0"),
    pytest.param("QW 10", Reply.BLOCKS, fixture("qw10_scope.bin"), id="QW_10"),
    pytest.param("QW 20", Reply.BLOCKS, fixture("qw20_scope.bin"), id="QW_20"),
    pytest.param("QM", Reply.LINE, fixture("qm_table_scope.bin").rstrip(b"\r"), id="QM"),
    pytest.param("QM 11", Reply.LINE, fixture("qm11_scope.bin").rstrip(b"\r"), id="QM_11"),
    pytest.param("QM 21", Reply.LINE, fixture("qm21_scope.bin").rstrip(b"\r"), id="QM_21"),
    pytest.param("QM 11,21", Reply.LINE, fixture("qm11_scope.bin").rstrip(b"\r") + b","
                 + fixture("qm21_scope.bin").rstrip(b"\r"), id="QM_11_21"),
    pytest.param("QP 0,0", Reply.SCREEN, fixture("qp_scope.bin"), id="QP_0_0"),
])
def test_scope_mode_answers_the_recorded_reply(command, reply, expected):
    assert fake_link(mode="scope").exchange(command, reply) == expected


@pytest.mark.parametrize("command, reply, expected", [
    pytest.param("QS", Reply.SETUP, fixture("qs_meter.bin"), id="QS"),
    pytest.param("QM", Reply.LINE, fixture("qm_table_meter.bin").rstrip(b"\r"), id="QM"),
    pytest.param("QM 11", Reply.LINE, fixture("qm11_meter.bin").rstrip(b"\r"), id="QM_11"),
])
def test_meter_mode_answers_the_recorded_reply(command, reply, expected):
    assert fake_link(mode="meter").exchange(command, reply) == expected


@pytest.mark.parametrize("command, reply, expected", [
    pytest.param("QW 11", Reply.BLOCKS, fixture("qw11_trend.bin"), id="QW_11"),
    pytest.param("QW 21", Reply.BLOCKS, fixture("qw21_trend.bin"), id="QW_21"),
    pytest.param("QW 11,S", Reply.BLOCKS, fixture("qw11_s_trend.bin"), id="QW_11_S"),
    pytest.param("QW 21,S", Reply.BLOCKS, admin_block(fixture("qw21_trend.bin")), id="QW_21_S"),
    pytest.param("QM", Reply.LINE, fixture("qm_table_trend.bin").rstrip(b"\r"), id="QM"),
    pytest.param("QM 11", Reply.LINE, fixture("qm11_scope.bin").rstrip(b"\r"), id="QM_11"),
    pytest.param("QM 21", Reply.LINE, fixture("qm21_scope.bin").rstrip(b"\r"), id="QM_21"),
])
def test_trend_mode_answers_the_recorded_reply(command, reply, expected):
    # each fresh link: a QM or QW ends the recording, so a second request would find the meter in HOLD
    assert fake_link(mode="trend").exchange(command, reply) == expected


@pytest.mark.parametrize("mode", ["trend", "trend_stopped"])
def test_trend_modes_answer_the_same_trends(mode):
    assert fake_link(mode=mode).exchange("QW 11", Reply.BLOCKS) == fixture("qw11_trend.bin")


@pytest.mark.parametrize("mode, command", [
    ("scope", "QW 11"), ("scope", "QW 21"), ("scope", "QW 11,S"), ("scope", "QW 21,S"), ("scope", "QM 31"),
    ("meter", "QW 10"), ("meter", "QW 11"), ("meter", "QW 20"), ("meter", "QM 21"),
    ("trend", "QW 10"), ("trend", "QW 20"), ("trend", "QM 31"),
])
def test_refused_requests_get_acknowledge_2(mode, command):
    with pytest.raises(FlukeRejected) as refused:
        fake_link(mode=mode).exchange(command, Reply.BLOCKS if command.startswith("QW") else Reply.LINE)
    assert refused.value.ack == 2


# ---- status, HOLD and the speed ----------------------------------------------------------------------------

def test_status_is_normal_scope_and_recording_in_trend():
    assert fake_link(mode="scope").exchange("IS", Reply.LINE) == NORMAL_STATUS
    assert fake_link(mode="trend").exchange("IS", Reply.LINE) == RECORDING_STATUS


def test_ho_sets_hold_and_at_clears_it():
    link = fake_link(mode="scope")
    link.exchange("HO", Reply.ACK)
    assert link.exchange("IS", Reply.LINE) == HOLD_STATUS
    link.exchange("AT", Reply.ACK)
    assert link.exchange("IS", Reply.LINE) == NORMAL_STATUS


def test_pc_19200_switches_the_speed():
    link = fake_link(identify=False)                    # nothing is said to the meter before the test does
    port = link._port
    assert port.baudrate == 1200 and port.meter_baud == 1200     # both ends at the power-on speed
    link.exchange("PC 19200", Reply.ACK)
    assert port.meter_baud == 19200                     # the meter has switched; the host has not yet
    port.baudrate = 19200                               # the host follows, as the link does after PC
    assert link.exchange("IS", Reply.LINE) == NORMAL_STATUS


# ---- the TrendPlot recording rule -----------------------------------------------------------------------------

@pytest.mark.parametrize("command, reply", [
    ("ID", Reply.LINE), ("IS", Reply.LINE), ("RT", Reply.LINE), ("RD", Reply.LINE),
    ("CV", Reply.LINE), ("PC 19200", Reply.ACK),
])
def test_status_and_clock_commands_do_not_stop_a_recording(command, reply):
    link = fake_link(mode="trend")
    link.exchange(command, reply)
    assert link._port.stopped_by is None
    assert link.exchange("IS", Reply.LINE) == RECORDING_STATUS


@pytest.mark.parametrize("command, reply", [
    ("QM", Reply.LINE), ("QM 11", Reply.LINE), ("QW 11,S", Reply.BLOCKS), ("QW 21", Reply.BLOCKS),
])
def test_answered_qm_and_qw_stop_a_recording(command, reply):
    link = fake_link(mode="trend")
    link.exchange(command, reply)
    assert link._port.stopped_by == command
    assert link.exchange("IS", Reply.LINE) == HOLD_STATUS


@pytest.mark.parametrize("command, reply", [("QW 10", Reply.BLOCKS), ("QM 31", Reply.LINE)])
def test_refused_qm_and_qw_stop_a_recording(command, reply):
    link = fake_link(mode="trend")
    with pytest.raises(FlukeRejected) as refused:
        link.exchange(command, reply)
    assert refused.value.ack == 2
    assert link._port.stopped_by == command
    assert link.exchange("IS", Reply.LINE) == HOLD_STATUS


# ---- setups: the stored registers ----------------------------------------------------------------------------

def test_stored_setup_comes_back_as_it_was_stored():
    link = fake_link(mode="scope")
    link.exchange("SS 1", Reply.ACK)
    assert link.exchange("QS 1", Reply.SETUP) == fixture("qs_scope_200us.bin")


@pytest.mark.parametrize("command", ["SS 0", "SS 16", "SS 17", "RS 0", "RS 16", "RS 2"])
def test_register_outside_1_to_15_or_empty_is_acknowledge_2(command):
    # the bench log (findings.md, 2026-12-05 14:05): SS 0, SS 16 and SS 17 each answer acknowledge 2
    with pytest.raises(FlukeRejected) as refused:
        fake_link(mode="scope").exchange(command, Reply.ACK)
    assert refused.value.ack == 2


def test_qs_16_is_acknowledge_2_as_recorded():
    # the bench log (findings.md, 2026-12-05 14:05): QS 16 answers acknowledge 2, not the 123's acknowledge 1
    with pytest.raises(FlukeRejected) as refused:
        fake_link(mode="scope").exchange("QS 16", Reply.SETUP)
    assert refused.value.ack == 2


def test_sim199c_ps_keeps_edited_block():
    link = fake_link(mode="scope")
    edited = edit_setup(fixture("qs_scope_200us.bin"), {111: bytes.fromhex("0000001800")})
    with_sentinel = build_setup([SetupNode(17, b"\x00\x02\x00\x99\x99\xb1", last=False), *parse_setup(edited)])
    link.program_setup(with_sentinel)
    assert link.exchange("QS", Reply.SETUP) == with_sentinel


# ---- acquisition mode, given traces and the replay buffer (bench 2026-12-17, hardware-notes 199C-7) ---------

def test_glitch_off_answers_the_recorded_16_bit_traces():
    link = fake_link(mode="scope")
    link._port.setup = edit_setup(link._port.setup, {35: b"\x00"})          # normal
    assert link.exchange("QW 10", Reply.BLOCKS) == fixture("qw10_normal_200us.bin")
    assert link.exchange("QW 20", Reply.BLOCKS) == fixture("qw20_normal_200us.bin")
    link._port.setup = edit_setup(link._port.setup, {35: b"\x40"})          # smooth
    assert link.exchange("QW 10", Reply.BLOCKS) == fixture("qw10_smooth_200us.bin")


def test_given_traces_answer_qw_10_and_20():
    link = fake_link(mode="scope", traces={10: fixture("qw10_partial_100ms.bin"), 20: fixture("qw20_held_100ms.bin")})
    assert link.exchange("QW 10", Reply.BLOCKS) == fixture("qw10_partial_100ms.bin")
    assert link.exchange("QW 20", Reply.BLOCKS) == fixture("qw20_held_100ms.bin")


def test_rp_reports_screens_and_index_and_rp_n_holds_until_at():
    link = fake_link(mode="scope")
    link._port.setup = edit_setup(link._port.setup, {35: b"\x00"})
    assert link.exchange("RP", Reply.LINE) == b"22,0"
    link.exchange("RP -3", Reply.ACK)
    assert link.exchange("IS", Reply.LINE) == HOLD_STATUS
    assert link.exchange("RP", Reply.LINE) == b"22,-3"
    assert link.exchange("QW 10", Reply.BLOCKS) == fixture("qw10_scope.bin")     # a past screen: 300 pairs
    link.exchange("AT", Reply.ACK)
    assert link.exchange("RP", Reply.LINE) == b"22,0"
    assert link.exchange("IS", Reply.LINE) == NORMAL_STATUS


@pytest.mark.parametrize("command", ["RP 1", "RP -100"])
def test_rp_outside_0_to_minus_99_is_acknowledge_1(command):
    link = fake_link(mode="scope", replay_count=100)
    link.exchange("RP -99", Reply.ACK)                  # the edge is taken (the 123's fake refuses every RP)
    with pytest.raises(FlukeRejected) as refused:
        link.exchange(command, Reply.ACK)
    assert refused.value.ack == 1


def test_rp_older_than_the_buffer_is_acknowledge_2_and_keeps_the_screen():
    """The bench, 2026-12-17 (hardware-notes 199C-7): with 20 screens held, RP -19 was taken and RP -20 refused
    with acknowledge 2, the meter staying on -19."""
    link = fake_link(mode="scope", replay_count=20)
    link.exchange("RP -19", Reply.ACK)
    with pytest.raises(FlukeRejected) as refused:
        link.exchange("RP -20", Reply.ACK)
    assert refused.value.ack == 2
    assert link.exchange("RP", Reply.LINE) == b"20,-19"
