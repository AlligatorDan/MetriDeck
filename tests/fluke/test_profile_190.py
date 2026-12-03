"""The Fluke 190 Series II: its profiles, its block framing, its readings, and a simulated one.

Nothing here touches a serial port, a real meter or a real service: every meter is built on
`sim190.fake_link`, and the two waveform replies come from `fixtures/190/`, encoded by hand from the
programming reference rather than by the codec that is tested against them.

The owner's meter is a two-channel Series II; the four-channel one is the plan's structural proof
(ruling R5), so both are here and the plan's tests run on the four-channel fake.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

from freescope.errors import FlukeRejected, ProtocolError
from freescope.instruments.fluke import profiles
from freescope.instruments.fluke.codec import (
    decode_admin,
    decode_samples,
    parse_reading_table,
    split_waveform,
    status_flags,
    waveform_framing,
)
from freescope.instruments.fluke.link import Reply, SerialLink
from freescope.instruments.fluke.profiles import PROFILE_123, PROFILE_190_II, PROFILE_190_II_2CH
from freescope.instruments.fluke.scopemeter import FlukeScopeMeter
from freescope.instruments.fluke.sim123 import fake_link as fake_123_link
from freescope.instruments.fluke.sim190 import FakeFluke190Port, fake_link

FIXTURES = Path(__file__).parent / "fixtures" / "190"
SCOPE = (FIXTURES / "qw10_scope.bin").read_bytes()
TREND = (FIXTURES / "qw11_trend.bin").read_bytes()


def port_of(meter) -> FakeFluke190Port:
    """The simulated meter behind a link, as `test_f123` reaches its own."""
    return meter._link._port


def meter_for(model: str = "fluke190", *, mode: str = "scope", **port_kwargs) -> FlukeScopeMeter:
    return FlukeScopeMeter(fake_link(model=model, mode=mode, **port_kwargs))


def rehang(payload: bytes, admin_header: int, sample_header: int) -> bytes:
    """A fixture with other block header bytes. A header byte is not summed, so the checksums hold."""
    out = bytearray(payload)
    out[2] = admin_header
    out[payload.index(b",") + 3] = sample_header
    return bytes(out)


def epson_screen(bands: list[bytes]) -> bytes:
    """A QP 0,0 reply in Epson framing: a length prefix, one band per 8 rows, the FF ESC @ footer."""
    body = b"".join(b"\x1b*\x04" + bytes([len(band) % 256, len(band) // 256]) + band + b"\r\n"
                    for band in bands)
    return f"{len(body)},".encode("ascii") + b"\x1b@" + body + b"\x0c\x1b@"


# ---- the two profiles --------------------------------------------------------------------------------

def test_profile_190_ii_four_channel_numbers():
    profile = PROFILE_190_II
    assert (profile.model_id, profile.display_name) == ("fluke190", "Fluke 190 Series II")
    assert profile.inputs == ("A", "B", "C", "D")
    assert profile.normal_trace == {"A": 10, "B": 20, "C": 50, "D": 60}       # p. 41
    assert profile.minmax_trace == {}                                         # refused: no min/max record
    assert profile.trend_trace == {"A": 11, "B": 21, "C": 31, "D": 41}        # p. 41
    assert list(profile.reading_fields.items()) == [("R1", 11), ("R2", 21), ("R3", 31), ("R4", 41)]
    assert (profile.framing, profile.trend_tuple) == ("190", "min_avg_max")
    assert profile.screen == (0, 320, 240)                                    # QP 0: Epson, 4:3 (p. 34)
    assert (profile.baud, profile.transfer_baud) == ("fixed", 1200)           # p. 25: PC is not used
    assert profile.qs_registers is None                                       # QS reads the active setup
    assert profile.store_registers == range(1, 16)                            # SS and RS (p. 48)
    assert profile.recall_holds is True                                       # RS leaves a Series II held
    assert (profile.trend_probe, profile.b_off_fallback) == ("qw_admin", False)
    assert (profile.has_cv, profile.screen_text_in_setup) == (False, False)   # no CV in the 190 reference

    assert profile.id_match("Fluke-190-504;V01.02;2016-05-01;English")        # p. 5: `Fluke-190-502'
    assert profile.id_match("FLUKE 190-504;V01.02")
    assert not profile.id_match("Fluke-190-502;V01.02;2016-05-01;English")
    assert not profile.id_match("FLUKE 199C;V01.00;2009-01-12;English")
    assert not profile.id_match("FLUKE 123;V02.04;2009-01-12;English")


def test_profile_190_ii_two_channel_numbers():
    """The owner's meter (ruling R5): the same framing and rules, two inputs, and a 2 in the type number."""
    profile = PROFILE_190_II_2CH
    assert (profile.model_id, profile.display_name) == ("fluke190-2ch", "Fluke 190 Series II (2 channels)")
    assert profile.inputs == ("A", "B")
    assert profile.normal_trace == {"A": 10, "B": 20}
    assert profile.trend_trace == {"A": 11, "B": 21}
    assert profile.minmax_trace == {}
    assert list(profile.reading_fields.items()) == [("R1", 11), ("R2", 21), ("R3", 31), ("R4", 41)]
    changed = {name for name in profile.__dataclass_fields__
               if getattr(profile, name) != getattr(PROFILE_190_II, name)}
    assert changed == {"model_id", "display_name", "id_match", "inputs", "normal_trace", "trend_trace"}

    assert profile.id_match("Fluke-190-502;V01.02;2016-05-01;English")
    assert not profile.id_match("Fluke-190-504;V01.02;2016-05-01;English")


def test_both_190_profiles_are_registered_by_model_id():
    assert profiles.PROFILES["fluke190"] is PROFILE_190_II
    assert profiles.PROFILES["fluke190-2ch"] is PROFILE_190_II_2CH
    assert profiles.profile_for("fluke190-2ch") is PROFILE_190_II_2CH
    assert profiles.PROFILES["fluke123"] is PROFILE_123


def test_an_unknown_scopemeter_is_refused():
    """A 199C is a 190-family meter, but not a Series II: neither profile is driven by it."""
    for model in ("fluke190", "fluke190-2ch"):
        with pytest.raises(ProtocolError, match="does not identify as a Fluke 190 Series II"):
            fake_link(model=model, identity="FLUKE 199C;V01.00;2009-01-12;English")


# ---- the 190 block framing ---------------------------------------------------------------------------

def test_190_framing_table():
    """Ruling R6: an administration block has a 2-byte length, a sample block a 4-byte one, and the header
    byte never chooses the width - the kind of block does."""
    widths = waveform_framing("190")
    assert (widths.admin_length_bytes, widths.sample_length_bytes) == (2, 4)
    assert widths.admin_length == 47
    assert set(widths.admin_headers) == {0, 128, 144} and set(widths.sample_headers) == {129, 144}
    assert waveform_framing("123").admin_length == 31


@pytest.mark.parametrize("admin_header", [0, 128, 144])
def test_every_190_administration_header_is_accepted(admin_header):
    admin, samples = split_waveform(rehang(SCOPE, admin_header, 129), framing="190")
    assert admin is not None and samples is not None
    assert decode_admin(admin, framing="190").y_resolution == pytest.approx(1e-3)


@pytest.mark.parametrize("sample_header", [129, 144])
def test_every_190_sample_header_is_accepted(sample_header):
    admin, samples = split_waveform(rehang(SCOPE, 144, sample_header), framing="190")
    assert decode_samples(samples).values.tolist() == [0, 1000, -1000, 5000, -5000]


def test_another_block_header_byte_is_refused_by_name():
    with pytest.raises(ProtocolError, match="header byte 7"):
        split_waveform(rehang(SCOPE, 7, 129), framing="190")
    with pytest.raises(ProtocolError, match="header byte 200"):
        split_waveform(rehang(SCOPE, 144, 200), framing="190")


def test_190_administration_only_reply():
    """`QW 11,S`: one block, and a header byte that could be either kind is the administration at its
    fixed length."""
    admin_only = SCOPE[:SCOPE.index(b",")] + b"\r"
    admin, samples = split_waveform(admin_only, framing="190")
    assert samples is None
    assert len(admin) == waveform_framing("190").admin_length


# ---- captures and TrendPlot through the simulated meter -----------------------------------------------

def test_190_scope_block_decodes_through_serial_exchange():
    """The hand-encoded `QW 10` reply, sent by the fake and read by the codec: scaled values and count."""
    link = fake_link(model="fluke190")
    port_of_link = link._port
    port_of_link.replies["QW 10"] = SCOPE
    with FlukeScopeMeter(link) as meter:
        capture, settings = meter.capture("A")

    trace = capture.traces[1]
    assert trace.volts.tolist() == pytest.approx([0.0, 1.0, -1.0, 5.0, -5.0])
    assert len(trace.volts) == 5
    assert trace.srate == pytest.approx(50000.0)                 # 20 us between samples
    assert trace.trigger_index == 10                             # 200 us before the first sample
    assert trace.unit == "V"
    assert trace.count == pytest.approx(1e-3)                    # 1 mV per least significant bit
    assert settings["Instrument"] == "Fluke 190 Series II"
    assert settings["Channel 1 label"] == "A"
    assert "Fluke identity" in settings
    # no 190 setup map yet: the capture is kept without the 123's scales and settings
    assert not any(key.startswith(":CHANnel") for key in settings)


def test_190_capture_keeps_the_settings_it_has_without_a_setup_map():
    with meter_for("fluke190") as meter:
        capture, settings = meter.capture("AB")
    assert sorted(capture.traces) == [1, 2]
    assert settings["Channel 2 label"] == "B"


def test_190_trace_numbers_are_the_profile_s_for_every_input():
    with meter_for("fluke190") as meter:
        meter.capture("ACD")
    sent = [line for line in port_of(meter).log if line.startswith("QW")]
    assert sent == ["QW 10", "QW 50", "QW 60"]


def test_190_minmax_capture_is_refused():
    with meter_for("fluke190") as meter:
        with pytest.raises(ValueError, match="min/max capture is not available on Fluke 190 Series II"):
            meter.capture("A", minmax=True)
    assert not any(line.startswith("QW") for line in port_of(meter).log)      # refused before sending


def test_190_trend_triplets_and_markers():
    """`QW 11` of a Series II: 16-bit minimum/maximum/average triplets, with the invalid marker for a step
    the meter has not filled."""
    link = fake_link(model="fluke190", mode="trend")
    link._port.replies["QW 11"] = TREND
    with FlukeScopeMeter(link) as meter:
        record = meter.trend("A")

    assert record.channel == "A" and record.unit == "V"
    assert record.minimum[:2].tolist() == pytest.approx([-2.0, -1.0])
    assert record.maximum[:2].tolist() == pytest.approx([3.0, 1.0])
    assert np.isnan(record.minimum[2]) and np.isnan(record.maximum[2])       # the step it has not filled
    assert record.step_s == pytest.approx(1e-3)
    assert record.meter_stamp == datetime(2012, 3, 14, 10, 11, 12)
    assert record.meter_start == datetime(2012, 3, 14, 10, 11, 11, 998000)   # two filled steps to the stamp


def test_190_trend_plot_probe_reads_the_administration_block():
    """`trend_probe="qw_admin"`: TrendPlot is on when the downloaded record says it is (no QM 13)."""
    with meter_for("fluke190", mode="scope") as meter:
        assert meter.trend_active() is False
        assert port_of(meter).log[-1] == "QW 11,S"
    with meter_for("fluke190", mode="trend") as meter:
        assert meter.trend_active() is True


def test_190_trend_plot_record_refused_while_it_is_off():
    with meter_for("fluke190", mode="scope") as meter:
        with pytest.raises(ProtocolError, match="TrendPlot is not on"):
            meter.trend("A")


# ---- readings, named by display slot ------------------------------------------------------------------

def test_190_readings_named_by_slot_with_the_source_the_meter_reports():
    with meter_for("fluke190-2ch") as meter:
        assert meter.reading("R3") == pytest.approx(3.0)
        assert meter.readings() == {"R1": pytest.approx(1.0), "R2": pytest.approx(2.0),
                                    "R3": pytest.approx(3.0), "R4": pytest.approx(4.0)}
        assert meter.reading_sources() == {"R1": "A", "R2": "B", "R3": "A", "R4": "B"}
    assert [line for line in port_of(meter).log if line.startswith("QM")] == [
        "QM 31", "QM 11", "QM 21", "QM 31", "QM 41", "QM"]


def test_190_four_channel_reading_slots_read_the_four_inputs():
    with meter_for("fluke190") as meter:
        assert meter.reading_sources() == {"R1": "A", "R2": "B", "R3": "C", "R4": "D"}


def test_a_model_that_names_its_readings_by_input_answers_the_source_from_the_name():
    """The 123's reading names already say which input they read, so it is not asked."""
    link = fake_123_link(mode="scope")
    with FlukeScopeMeter(link) as meter:
        sources = meter.reading_sources()
    assert sources["A.main"] == "A" and sources["B.sub"] == "B"
    assert "QM" not in link._port.log


def test_the_reading_table_is_the_meter_s_own_words():
    table = parse_reading_table("11,1,1,1,2,0,1.0E-3,21,0,2,1,2,0,1.0E-3")
    assert [(info.number, info.valid, info.source, info.unit) for info in table] == [
        (11, True, 1, "V"), (21, False, 2, "V")]
    assert table[0].characteristic == 2
    with pytest.raises(ProtocolError, match="reading table"):
        parse_reading_table("11,1,1")
    with pytest.raises(ProtocolError, match="reading table"):
        parse_reading_table("")


# ---- commands the Series II does not answer -----------------------------------------------------------

def test_190_unsupported_commands_refused():
    """`CV` and `QM 13` are not in the 190 reference: the simulated meter refuses both, and the model never
    asks for one."""
    with meter_for("fluke190") as meter:
        before = list(port_of(meter).log)
        assert meter.interface_version() == ""
        assert port_of(meter).log == before                                  # not even asked
        for command in ("CV", "QM 13"):
            with pytest.raises(FlukeRejected) as refused:
                meter._link.exchange(command, Reply.LINE)
            assert (refused.value.ack, refused.value.error_word) == (1, 1)
            assert "illegal command" in str(refused.value)


# ---- the 320 x 240 screen ----------------------------------------------------------------------------

def test_190_screen_320_wide():
    """A Series II screen is 4:3 (p. 34): pixels past column 240 survive decoding."""
    bands = [b"\x00" * 320 for _ in range(30)]
    bands[20] = b"\x00" * 300 + b"\x80" + b"\x00" * 19          # one dot at column 300, row 160
    link = fake_link(model="fluke190")
    link._port.replies["QP 0,0"] = epson_screen(bands)
    with FlukeScopeMeter(link) as meter:
        image = meter.screenshot()
    assert image.shape == (240, 320)
    assert image[160, 300]
    assert image.sum() == 1


# ---- fixed baud through the whole lifecycle (ruling T1-b) ----------------------------------------------

def test_fixed_baud_whole_lifecycle():
    """`baud="fixed"`: the port is opened once, at the profile's speed, and `PC` is never sent - not on
    open, not after a reset, not while recovering from an abort, not on close."""
    opened: list[tuple[str, int]] = []

    def opener(name: str, baud: int, **kwargs) -> FakeFluke190Port:
        opened.append((name, baud))
        return FakeFluke190Port(interrupt_after="QW 10")        # Ctrl-C once the transfer has begun

    link = SerialLink("FAKE", profile=PROFILE_190_II, open_port=opener)
    link.open()
    port = link._port
    link.exchange("IS", Reply.LINE)
    link.settle_command("RI")
    with pytest.raises(KeyboardInterrupt):
        link.exchange("QW 10", Reply.BLOCKS)                    # Ctrl-C part-way through a transfer
    assert port.escapes >= 1                                    # the abort ran
    link.resync()
    assert link.exchange("IS", Reply.LINE).isdigit()
    link.close()

    assert opened == [("FAKE", 1200)]                            # one open, one speed
    assert [line for line in port.log if line.split(" ")[0] == "PC"] == []
    assert link.unrestored is None
    assert port.meter_baud == 1200                               # the simulated meter never moved
    assert port.baud_requests == []                              # and it was never asked to move


def test_a_fixed_baud_link_programs_a_setup_and_never_asks_for_a_speed():
    """`PS`, the largest thing the link sends, with the same rule: the meter is read at its own speed
    before it and afterwards, and no `PC` is in between."""
    link = fake_link(model="fluke190")
    port = link._port
    raw = link.exchange("QS", Reply.SETUP, retry_rejected=True)
    link.program_setup(raw)
    assert link.exchange("QS", Reply.SETUP, retry_rejected=True) == raw
    link.close()
    assert [line for line in port.log if line.split(" ")[0] == "PC"] == []
    assert port.meter_baud == 1200


def test_a_fixed_baud_meter_is_not_asked_for_a_screen_at_another_speed():
    """The scan-style identify looks at one speed only when the meter has one speed."""
    opened: list[int] = []

    def opener(name: str, baud: int, **kwargs) -> FakeFluke190Port:
        opened.append(baud)
        port = FakeFluke190Port()
        port.meter_baud = 1200
        return port

    link = SerialLink("FAKE", profile=PROFILE_190_II, open_port=opener)
    assert link.identify_only(0.05) == "Fluke-190-504;V01.02;2016-05-01;English"
    assert opened == [1200]


# ---- setups, HOLD, and the rest of the profile's rules --------------------------------------------------

def test_190_setup_has_no_readable_words_and_no_decoded_settings():
    with meter_for("fluke190") as meter:
        assert meter.setup().nodes and meter.setup().text == ""
        with pytest.raises(ProtocolError, match="setup settings of framing '190' is not yet supported"):
            meter.settings()


def test_190_reads_only_its_present_setup_but_stores_and_recalls_fifteen():
    with meter_for("fluke190") as meter:
        assert meter.setup().nodes and meter.setup().text == ""
        with pytest.raises(ValueError, match="reads only its present setup"):
            meter.setup(1)
        meter.store_setup(15)
        meter.recall_setup(15)
        with pytest.raises(ValueError, match="setup register must be 1 to 15"):
            meter.recall_setup(16)
    assert [line for line in port_of(meter).log if line[:2] in ("QS", "SS", "RS")] == [
        "QS", "QS", "SS 15", "RS 15"]


def test_190_recall_holds_the_display_and_arm_runs_it_again():
    """`recall_holds=True`: `RS` leaves a Series II held (IS bit 8, p. 23), and `AT` starts it again."""
    with meter_for("fluke190") as meter:
        meter.store_setup(3)
        assert not meter.status().word & 256
        meter.recall_setup(3)
        assert meter.status().word & 256
        assert "Instrument in HOLD" in meter.status().flags
        meter.arm()
        assert not meter.status().word & 256
        meter._link.exchange("HO", Reply.ACK)
        assert meter.status().word & 256
    assert [line for line in port_of(meter).log if line in ("SS 3", "RS 3", "AT", "HO")] == [
        "SS 3", "RS 3", "AT", "HO"]


def test_190_status_words_are_named_as_the_190_manual_names_them():
    assert status_flags(256, framing="190") == ["Instrument in HOLD"]
    assert status_flags(4, framing="190") == ["Recording"]
    assert status_flags(12392, framing="190") == ["AutoRanging", "Battery connected",
                                                  "Power adapter connected", "Triggered", "Instrument on"]
    assert status_flags(4) == ["Refreshing"]                     # the 123's own words, unchanged


# ---- the two-channel fake (ruling R5) -----------------------------------------------------------------

def test_2ch_capture_sends_only_the_two_inputs_traces():
    with meter_for("fluke190-2ch") as meter:
        capture = meter.capture("AB")[0]
    assert sorted(capture.traces) == [1, 2]
    assert [line for line in port_of(meter).log if line.startswith("QW")] == ["QW 10", "QW 20"]


def test_2ch_capture_of_a_third_input_is_refused_before_anything_is_sent():
    with meter_for("fluke190-2ch") as meter:
        with pytest.raises(ValueError, match='channels must be "A", "B" or "AB", not \'C\''):
            meter.capture("C")
        with pytest.raises(ValueError, match='channel must be "A" or "B", not \'C\''):
            meter.trend("C")
    assert port_of(meter).log == ["ID"]                          # nothing but the identification


@pytest.mark.parametrize("command", ["QW 50", "QW 60", "QW 31", "QW 41"])
def test_2ch_fake_refuses_the_four_channel_traces(command):
    with meter_for("fluke190-2ch") as meter:
        with pytest.raises(FlukeRejected) as refused:
            meter._link.exchange(command, Reply.BLOCKS)
        assert (refused.value.ack, refused.value.error_word) == (1, 1)


def test_the_two_channel_fake_answers_a_two_channel_identity_and_the_four_channel_one_a_four_channel():
    with meter_for("fluke190-2ch") as two:
        assert two.identity == "Fluke-190-502;V01.02;2016-05-01;English"
        assert two.display_name == "Fluke 190 Series II (2 channels)"
    with meter_for("fluke190") as four:
        assert four.identity == "Fluke-190-504;V01.02;2016-05-01;English"
    with pytest.raises(ProtocolError, match="does not identify as a Fluke 190 Series II \\(2 channels\\)"):
        fake_link(model="fluke190-2ch", identity="Fluke-190-504;V01.02;2016-05-01;English")


@pytest.mark.parametrize("command", ["AS", "DS", "RI", "HO", "AT", "GL", "GR", "PC 9600"])
def test_the_fake_answers_every_action_the_command_table_lists(command):
    """`PC` is answered and ignored: a Series II has one speed (p. 25)."""
    with meter_for("fluke190") as meter:
        meter._link.exchange(command, Reply.ACK)
        assert meter.error_word()[0] == 0
        assert port_of(meter).meter_baud == 1200


@pytest.mark.parametrize("command", ["CV", "QM 13", "TA", "CM", "RP", "GD", "SO", "XX"])
def test_the_fake_refuses_everything_the_command_table_leaves_out(command):
    with meter_for("fluke190") as meter:
        with pytest.raises(FlukeRejected) as refused:
            meter._link.exchange(command, Reply.ACK)
        assert (refused.value.ack, refused.value.error_word) == (1, 1)


def test_the_fake_keeps_the_time_like_a_190():
    with meter_for("fluke190") as meter:
        assert meter.clock() == datetime(2012, 3, 14, 10, 11, 12)
        meter.sync_clock(datetime(2026, 12, 3, 9, 8, 7))
        assert meter.clock() == datetime(2026, 12, 3, 9, 8, 7)
