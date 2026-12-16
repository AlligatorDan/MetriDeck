"""The Fluke 190 Series II: its profiles, its block framing, its readings, and a simulated one.

Nothing here touches a serial port, a real meter or a real service: every meter is built on
`sim190.fake_link`, and the two waveform replies come from `fixtures/190/`, encoded by hand from the
programming reference rather than by the codec that is tested against them.

The owner's meter is a two-channel Series II; the four-channel one is the plan's structural proof
(ruling R5), so both are here and the plan's tests run on the four-channel fake.
"""
from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from metrideck.errors import FlukeRejected, ProtocolError, ScopeTimeout
from metrideck.instruments.fluke import profiles
from metrideck.instruments.fluke.codec import (
    ReadingInfo,
    SetupNode,
    build_setup,
    decode_admin,
    decode_samples,
    parse_reading_table,
    parse_setup,
    split_waveform,
    status_flags,
    waveform_framing,
)
from metrideck.instruments.fluke.link import MAX_SAMPLE_BLOCK_BYTES, Reply, SerialLink
from metrideck.instruments.fluke.profiles import PROFILE_123, PROFILE_190_II, PROFILE_190_II_2CH
from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter, Reading, _table_change
from metrideck.instruments.fluke.sim123 import fake_link as fake_123_link
from metrideck.instruments.fluke.sim190 import FakeFluke190Port, fake_link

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


def swap_step_tails(payload: bytes) -> bytes:
    """A QW reply with the last two values of every sample step exchanged. A checksum is a sum and nothing
    changes length, so the two replies differ only in the order of the values inside a step."""
    out = bytearray(payload)
    start = payload.index(b",") + 17       # `#0` header length format three markers count
    for at in range(start, len(payload) - 2, 6):
        out[at:at + 2], out[at + 2:at + 4] = payload[at + 2:at + 4], payload[at:at + 2]
    return bytes(out)


def samples_only(payload: bytes) -> bytes:
    """The sample block of a two-block QW reply, as a `,V` reply answers it."""
    return payload[payload.index(b",") + 1:]


def sample_bytes(fmt: int, width: int, markers, count: int, values) -> bytes:
    """A `<trace_samples>` body written out here, rather than by the codec that is tested against it: the
    format byte, the three markers at the width of one value, the count of steps, then the values."""
    def word(value: int) -> bytes:
        return int(value).to_bytes(width, "big", signed=bool(fmt & 0x80))

    return bytes([fmt]) + b"".join(map(word, markers)) + count.to_bytes(2, "big") + b"".join(map(word, values))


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
    """The two-channel Series II profile, bench-verified on a real Fluke 190-202 (`V11.46`)."""
    profile = PROFILE_190_II_2CH
    assert (profile.model_id, profile.display_name) == ("fluke190-2ch", "Fluke 190 Series II (2 channels)")
    assert profile.inputs == ("A", "B")
    assert profile.normal_trace == {"A": 10, "B": 20}
    assert profile.trend_trace == {"R1": 11, "R2": 21, "R3": 51, "R4": 61}
    assert profile.minmax_trace == {}
    assert list(profile.reading_fields.items()) == [("R1", 11), ("R2", 21), ("R3", 31), ("R4", 41)]
    assert (profile.trend_stamp, profile.queries_stop_recording, profile.trend_probe) == (
        "start", True, "is_recording")
    assert (profile.screen, profile.screen_encoding, profile.has_cv, profile.setup_map) == (
        (12, 320, 240), "fbrle2d", True, "190-2ch")
    changed = {name for name in profile.__dataclass_fields__
               if getattr(profile, name) != getattr(PROFILE_190_II, name)}
    assert changed == {
        "model_id", "display_name", "id_match", "inputs", "normal_trace", "trend_trace",
        "trend_stamp", "queries_stop_recording", "trend_probe", "screen", "screen_encoding",
        "has_cv", "setup_map", "fast_ps", "has_replay",
    }

    assert profile.id_match("FLUKE 190-202;V11.46;2017-07-25;ENGLISH")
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


# ---- the block headers, checked as they arrive over the link -------------------------------------------

@pytest.mark.parametrize("admin_header, sample_header, named", [
    (7, 129, "administration block header byte 7"),      # a byte no block of this framing carries
    (129, 129, "started with its sample block"),         # the second block, come first
    (144, 0, "sample block header byte 0"),              # an administration block where the samples belong
    (144, 200, "sample block header byte 200"),
])
def test_a_wrong_block_header_is_refused_before_its_length_is_read(admin_header, sample_header, named):
    """Ruling R6 through the serial reader, which is where it matters: the request says which kind of block
    comes next, so a header byte that kind never carries is refused naming it. Guessed at the other kind's
    length width instead - a 190's administration length is 2 bytes and its sample length 4 - the byte would
    be noticed only after the wrong number of bytes had been waited for, and the complaint would be a reply
    that does not add up or a meter that stopped responding, not the byte that is wrong."""
    link = fake_link(model="fluke190")
    link._port.replies["QW 10"] = rehang(SCOPE, admin_header, sample_header)
    with pytest.raises(ProtocolError, match=named):
        link.exchange("QW 10", Reply.BLOCKS)
    assert [line for line in link._port.log if line.startswith("QW")] == ["QW 10"]      # one try, then named


def test_an_unknown_sample_header_is_named_even_when_the_reply_is_cut_short_after_it():
    """The shape that used to lose the byte: a bad sample header with too few bytes after it. Read at a guessed
    width the reader waits for bytes that never arrive and reports a meter that stopped responding; read
    against the kind of block the request asked for, the header byte is the complaint, before any of the body
    is waited for."""
    link = fake_link(model="fluke190")
    link._port.replies["QW 10"] = rehang(SCOPE, 144, 200)[:SCOPE.index(b",") + 8]
    with pytest.raises(ProtocolError, match="sample block header byte 200"):
        link.exchange("QW 10", Reply.BLOCKS)


def test_a_reply_that_omits_the_block_the_request_asked_for_is_refused():
    """`QW <n>` asks for both blocks: an answer with one of them is refused, not read as a whole trace."""
    link = fake_link(model="fluke190")
    link._port.replies["QW 10"] = SCOPE[:SCOPE.index(b",")] + b"\r"
    with pytest.raises(ProtocolError, match="only part of the waveform it was asked for"):
        link.exchange("QW 10", Reply.BLOCKS)


def test_the_modifier_says_which_single_block_is_coming():
    """`,S` is answered by one administration block and `,V` by one sample block (p. 41), and the reader knows
    which it is being sent: it reads that block at the width its kind of length field has, and refuses a header
    byte the expected kind never carries.

    Header byte 144 is the one byte a Series II answers for both kinds, so it cannot be what tells them apart:
    a `QW <n>,V` answered with an administration block at 144 is caught when the block is decoded, not here."""
    link = fake_link(model="fluke190")
    port = link._port
    admin_only, samples_only_reply = SCOPE[:SCOPE.index(b",")] + b"\r", samples_only(SCOPE)
    port.replies["QW 11,S"] = admin_only
    port.replies["QW 10,V"] = samples_only_reply
    meter = FlukeScopeMeter(link)
    admin = meter._admin_block(11)
    assert (admin.y_unit, admin.x_unit) == ("V", "s") and not admin.is_trend
    admin, block = meter._waveform_part(10, ",V")
    assert admin is None and block.values.tolist() == [0, 1000, -1000, 5000, -5000]

    port.replies["QW 11,S"] = samples_only_reply               # a sample block, asked for as administration
    with pytest.raises(ProtocolError, match="administration block header byte 129"):
        meter._admin_block(11)
    port.replies["QW 10,V"] = admin_only[:2] + bytes([0]) + admin_only[3:]
    with pytest.raises(ProtocolError, match="sample block header byte 0"):
        meter._waveform_part(10, ",V")


# ---- a corrupt sample-block length never reaches `read()` (final review I6) -------------------------------

def corrupt_sample_length_reply(payload: bytes, length: int) -> bytes:
    """A `QW 10` reply whose sample block announces `length` body bytes: the administration block is the
    fixture's own, so the reader gets that far, and the sample block is `#0`, a header it allows, the
    4-byte length, and then nothing a real body would fill."""
    admin = payload[:payload.index(b",")]
    return admin + b"," + b"#0" + bytes([129]) + length.to_bytes(4, "big") + b"\r"


class Reading190Port(FakeFluke190Port):
    """The simulated Series II, recording every read size the link asks its port for."""

    def __init__(self, **kwargs: Any):
        super().__init__(**kwargs)
        self.read_sizes: list[int] = []

    def read(self, size: int = 1) -> bytes:
        self.read_sizes.append(size)
        return super().read(size)


@pytest.mark.parametrize("length", [0x7FFFFFF0, 0x00FFFFFF, MAX_SAMPLE_BLOCK_BYTES + 1])
def test_an_impossible_sample_block_length_is_refused_before_it_is_read(length):
    """Review I6: a 190 sample block's length is four bytes on the wire (appendix F), and pyserial
    allocates a buffer of the size `read()` is asked for before a byte of it arrives - a corrupt length
    like 0x7FFFFFF0 would ask for two gigabytes. A length no documented sample format and step count can
    need (p. 68: one format byte, three markers, a 2-byte step count, and at most 65535 steps of at most
    three values of at most seven bytes) is refused naming the length, and no read larger than the
    documented maximum is ever asked for."""
    port = Reading190Port(channels=4)
    link = SerialLink(port.port, profile=PROFILE_190_II, open_port=lambda *args, **kwargs: port)
    link.open()
    port.replies["QW 10"] = corrupt_sample_length_reply(SCOPE, length)
    with pytest.raises(ProtocolError, match=str(length)):
        link.exchange("QW 10", Reply.BLOCKS)
    # nothing of the announced size was ever asked for: the largest read of the exchange is a block body
    # this program would wait for, and no buffer of the corrupt length was allocated
    assert max(port.read_sizes) <= MAX_SAMPLE_BLOCK_BYTES + 1


def test_a_documented_sample_block_at_the_maximum_length_is_still_read():
    """The bound must not bite a real reply: a sample block of exactly the documented maximum is read in
    full. Its steps are the widest the format byte can name - 65535 triplets of 7-byte values - and the
    reader waits for all of them rather than refusing the length."""
    width, steps = 7, 65535
    body = bytes([0b0110_0000 | width]) + b"\x00" * (3 * width) + steps.to_bytes(2, "big") \
        + b"\x01" * (steps * 3 * width)               # a min/max/average triplet at the widest width
    reply = SCOPE[:SCOPE.index(b",")] + b"," + b"#0" + bytes([129]) \
        + len(body).to_bytes(4, "big") + body + bytes([sum(body) & 0xFF]) + b"\r"
    assert len(body) == MAX_SAMPLE_BLOCK_BYTES
    port = Reading190Port(channels=4)
    link = SerialLink(port.port, profile=PROFILE_190_II, open_port=lambda *args, **kwargs: port)
    link.open()
    port.replies["QW 10"] = reply
    payload = link.exchange("QW 10", Reply.BLOCKS)
    _, samples = split_waveform(payload, framing="190", parts=("administration", "sample"))
    block = decode_samples(samples, framing="190")
    assert block.width == width and len(block.values) == steps * 3
    # the one read of it asks for its body and its checksum: the bound is on the length the block announces
    assert max(port.read_sizes) == MAX_SAMPLE_BLOCK_BYTES + 1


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


def test_a_190_trace_that_arrives_as_min_max_pairs_is_kept():
    """Ruling T2-b. Every way a Series II acquires except `waveform options = normal` with glitch detect off,
    and ScopeRecord mode as well, answers its scope trace number with an 8-bit min/max pair (p. 41). That is
    the same record a 123 min/max capture keeps, so it is kept rather than refused: what stays refused for a
    190 is asking for a min/max record by number, which page 41 gives none."""
    with meter_for("fluke190", acquisition="minmax") as meter:
        capture, _ = meter.capture("A")

    trace = capture.traces[1]
    assert trace.envelope is not None                       # the envelope, as a 123 min/max capture keeps it
    low, high = trace.envelope
    assert low.tolist() == pytest.approx([0.010, 0.100, 0.200, 0.030])
    assert high.tolist() == pytest.approx([0.060, 0.160, 0.240, 0.090])
    assert trace.volts.tolist() == pytest.approx([0.035, 0.130, 0.220, 0.060])   # the midpoint of each step
    assert trace.count == pytest.approx(1e-3)


@pytest.mark.parametrize("trend, values", [
    (False, (70, 70, 90, 90)),                              # a trace request: Min=Max
    (True, (70, 70, 70, 90, 90, 90)),                       # a TrendPlot request: Min=Max=Ave
])
def test_the_111_sample_format_holds_what_the_request_asked_for(trend, values):
    """Appendix G's own interpreter (p. 76) reads `111` - a step whose values are all equal - as `Min=Max` for
    a trace and `Min=Max=Ave` for a TrendPlot record, so the request is what decides the width of a step."""
    block = decode_samples(sample_bytes(0x71, 1, (255, 0, 254), 2, values), framing="190", trend=trend)
    assert (block.minmax, block.triplets) == (True, trend)
    assert block.values.tolist() == list(values)


@pytest.mark.parametrize("framing, fmt, values, admitted", [
    ("123", 0x01, (20, 30), True),                                 # one sample per step
    ("123", 0x41, (20, 30, 40, 50), True),                         # a min/max pair
    ("123", 0x61, (20, 30, 40), False),                            # a triplet: a Series II's TrendPlot step
    ("123", 0x71, (20, 20, 30, 30), False),                        # Min=Max: a Series II's, ruling T2-b
    ("123", 0x51, (20, 30, 40), False),                            # 101: no manual gives it a meaning
    ("123", 0x11, (20, 30), False),                                # 001: neither does
    ("123", 0x0A, (20, 30, 40, 50, 60, 70), False),                # bit 3: neither manual defines it
    ("190", 0x01, (20, 30), True),                                  # a normal scope trace: 16-bit singles
    ("190", 0x41, (20, 30, 40, 50), True),                          # p. 41: ScopeRecord and the rest
    ("190", 0x61, (20, 30, 40, 50, 60, 70), True),                  # p. 41: TrendPlot triplets
    ("190", 0x71, (20, 20, 30, 30), True),                          # Appendix G p. 76: Min=Max on a trace
    ("190", 0x51, (20, 30, 40), False),                             # 101 and 001 are named by neither manual
    ("190", 0x11, (20, 30), False),
    ("190", 0x0A, (20, 30, 40, 50, 60, 70), False),                 # nor bit 3
])
def test_the_sample_formats_each_family_is_allowed_to_send(framing, fmt, values, admitted):
    """Ruling T2-b both ways: a Series II's combinations are admitted for it, and admitting them does not widen
    what a 123 accepts - whose format byte has bits 5 and 3 clear - nor what a Series II accepts, which stops
    at the four combinations the two manuals name. Every body here counts 2 steps, so its value count says
    which width the reader took."""
    markers = (255, 0, 254) if framing == "190" else (238, 18, 0)
    body = sample_bytes(fmt, 1, markers, 2, values)
    if admitted:
        assert decode_samples(body, framing=framing).values.tolist() == list(values)
    else:
        with pytest.raises(ProtocolError, match="unsupported waveform sample format"):
            decode_samples(body, framing=framing)


def test_190_trend_triplets_and_markers():
    """`QW 11` of a Series II: 16-bit min/max/average triplets (p. 41), with the invalid marker for a step
    the meter has not filled. The hand-encoded reply writes its steps as appendix F names them - minimum,
    maximum, average - and `trend()` reads them by value, so the order inside a step changes nothing."""
    link = fake_link(model="fluke190", mode="trend")
    link._port.replies["QW 11"] = TREND
    with FlukeScopeMeter(link) as meter:
        record = meter.trend("A")

    assert record.channel == "A" and record.unit == "V"
    assert record.minimum[:2].tolist() == pytest.approx([-2.0, -1.0])
    assert record.maximum[:2].tolist() == pytest.approx([3.0, 1.0])
    assert np.isnan(record.minimum[2]) and np.isnan(record.maximum[2])       # the step it has not filled
    assert record.step_s == pytest.approx(1e-3)
    assert record.meter_stamp == datetime(2012, 3, 14, 10, 11, 12)           # the raw stamp, kept as sent
    assert record.meter_start is None   # review I4: the reference (p. 67) never relates that stamp to the
                                        # sample grid, so no first-pair time is invented for a Series II


def test_the_simulator_s_trend_record_is_read_by_value_not_by_place():
    """Ruling T2-a, on the simulator's own reply rather than on a fixture: its steps are minimum, maximum,
    average, and the largest value in the record is 3 V. Read by place instead of by value - the third value
    of a step, as the other order the manual uses would put the maximum - this record's maximum would be the
    averages: 0.5 V, 0.1 V and 0 V."""
    with meter_for("fluke190", mode="trend") as meter:
        record = meter.trend("A")

    assert record.minimum[:3].tolist() == pytest.approx([-2.0, -1.0, -0.5])
    assert record.maximum[:3].tolist() == pytest.approx([3.0, 1.0, 0.5])
    assert np.nanmax(record.maximum) == pytest.approx(3.0)
    assert np.isnan(record.minimum[3]) and np.isnan(record.maximum[3])       # the step it has not filled


def test_a_trend_step_says_the_same_whatever_order_its_values_arrive_in():
    """The one place the reference contradicts itself - "Min/Max/Average" where it defines the format byte and
    Appendix G's interpreter reads it (pp. 68, 76), "Min/Average/Max" in the note on the count (p. 68) - cannot
    change a number MetriDeck reports. Here the last two values of every step are exchanged, which no checksum
    can catch because a sum is a sum and nothing changes length; the minimum and maximum stay as they were,
    because an average always lies between them."""
    link = fake_link(model="fluke190", mode="trend")
    link._port.replies["QW 11"] = swap_step_tails(TREND)
    with FlukeScopeMeter(link) as meter:
        record = meter.trend("A")

    assert record.minimum[:2].tolist() == pytest.approx([-2.0, -1.0])
    assert record.maximum[:2].tolist() == pytest.approx([3.0, 1.0])
    assert np.isnan(record.minimum[2]) and np.isnan(record.maximum[2])


def test_a_trend_step_with_one_unusable_value_keeps_its_other_two():
    """A Series II's step is three values and the reference never says which of them a marker lands on, so a
    marker inside a step cannot throw the whole step away: the minimum and maximum are taken over the values in
    it that are usable, and only a step with nothing usable in it is read as no value at all. A 123's pair
    keeps its own rule - one marker makes both ends NaN - because that is how the recorded 123 replies read."""
    steps = ((-2000, 3000, -32768),        # its average is the invalid marker
             (14000, 1000, 500),           # its minimum is the overload marker
             (-32768, -32768, -32768))     # nothing usable in it at all
    with meter_for("fluke190", mode="trend", trend_steps=steps) as meter:
        record = meter.trend("A")

    assert record.minimum[:2].tolist() == pytest.approx([-2.0, 0.5])
    assert record.maximum[:2].tolist() == pytest.approx([3.0, 1.0])
    assert np.isnan(record.minimum[2]) and np.isnan(record.maximum[2])


def test_a_last_trend_step_with_one_marker_keeps_its_values_and_the_raw_stamp():
    """A step that gives a minimum and maximum is a filled step for the values too: a record whose last step
    has a marker in one of its three values keeps that step's minimum and maximum, like the same record with
    the step whole. And since review I4 no first-pair time is derived for a Series II at all - the reference
    (p. 67) does not say where the stamp sits on the grid - both records keep only the raw stamp."""
    stamps = []
    for last in ((1000, 2000, 1500), (1000, 2000, -32768)):
        with meter_for("fluke190", mode="trend", trend_steps=((-2000, 3000, 500), last)) as meter:
            record = meter.trend("A")
        assert record.maximum[1] == pytest.approx(2.0)          # the marker is inside the step, not the step
        assert record.meter_start is None
        stamps.append(record.meter_stamp)
    assert stamps[0] == stamps[1] == datetime(2012, 3, 14, 10, 11, 12)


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
    """Slots, not inputs: the meter says which input each of its four displays reads. That slots 3 and 4 of a
    two-channel meter read A and B at all, let alone which input they read, is a bench assumption (ruling R5):
    the 2012 reference's table marks measurements 1-4 available without saying a two-channel model has fewer."""
    with meter_for("fluke190-2ch") as meter:
        assert meter.reading("R3") == pytest.approx(3.0)
        assert meter.readings() == {"R1": pytest.approx(1.0), "R2": pytest.approx(2.0),
                                    "R3": pytest.approx(3.0), "R4": pytest.approx(4.0)}
        assert meter.reading_sources() == {"R1": "A", "R2": "B", "R3": "A", "R4": "B"}
    assert [line for line in port_of(meter).log if line.startswith("QM")] == [
        "QM 31", "QM 11", "QM 21", "QM 31", "QM 41", "QM"]


def test_one_acquisition_answers_a_value_with_the_input_the_meter_says_it_reads():
    """A value and the meter's own source for it, from one acquisition: asked one after the other they could
    be two different states of a meter that changes its displays by itself. `R3` of the two-channel meter is
    the plan's test for this - the slot whose source only the meter can name."""
    with meter_for("fluke190-2ch") as meter:
        readings = meter.readings_with_sources()

    assert readings["R3"].name == "R3"
    assert readings["R3"].value == pytest.approx(3.0)
    assert readings["R3"].source == "A"
    assert readings["R3"].unit == "V" and readings["R3"].valid
    assert {name: reading.source for name, reading in readings.items()} == {
        "R1": "A", "R2": "B", "R3": "A", "R4": "B"}
    assert [line for line in port_of(meter).log if line.startswith("QM")] == [
        "QM", "QM 11", "QM 21", "QM 31", "QM 41", "QM"]     # the table, its values, the table again


def test_a_meter_that_moves_its_displays_once_is_acquired_again_from_the_new_table():
    """Ruling T2-c: no single Fluke query answers a value and its source together, so the values are bracketed
    by the slot table on both sides. A meter that changes its displays in between cannot be labelled from the
    table on one side of the change, so it is asked again - and the second time both tables agree, which is the
    answer MetriDeck reports."""
    link = fake_link(model="fluke190-2ch", table_changes=1)
    with FlukeScopeMeter(link) as meter:
        readings = meter.readings_with_sources()

    assert {name: reading.source for name, reading in readings.items()} == {
        "R1": "B", "R2": "A", "R3": "B", "R4": "A"}         # the rotated table, not the one before the change
    assert readings["R1"].value == pytest.approx(1.0)      # the values themselves are the meter's own numbers
    asked = [line for line in link._port.log if line.startswith("QM")]
    assert asked == ["QM", "QM 11", "QM 21", "QM 31", "QM 41", "QM",     # the first pass, which disagreed
                     "QM", "QM 11", "QM 21", "QM 31", "QM 41", "QM"]     # and the retry that agreed


def test_a_meter_that_keeps_moving_its_displays_is_refused_by_name():
    """One retry is enough for a meter that settles; a meter whose two tables never agree cannot be reported at
    all, because every value in the answer would be labelled from a table that no longer describes it."""
    link = fake_link(model="fluke190-2ch", table_changes=3)
    with FlukeScopeMeter(link) as meter:
        with pytest.raises(ProtocolError) as raised:
            meter.readings_with_sources()
    said = str(raised.value)
    assert "changed while they were being read" in said
    assert "slot 11: A then B" in said and "slot 21: B then A" in said    # it says what moved
    assert [line for line in link._port.log if line.startswith("QM")].count("QM") == 4   # two passes, no third


def test_a_reading_that_carries_the_no_reading_number_is_not_valid():
    """`valid` is about the value, not only about whether the meter answered the command. A slot the table
    calls valid, whose `QM <no>` the meter answers with 9.9E+37 - the number a Fluke sends when it has no
    reading - has no value, so it is not valid either, on a Series II or on a 123."""
    link = fake_link(model="fluke190-2ch")
    link._port.replies["QM 31"] = b"9.9E+37\r"
    with FlukeScopeMeter(link) as meter:
        readings = meter.readings_with_sources()
    assert readings["R3"].value is None and not readings["R3"].valid
    assert readings["R3"].source == "A" and readings["R3"].unit == "V"
    assert readings["R1"].value == pytest.approx(1.0) and readings["R1"].valid

    number = profiles.PROFILE_123.reading_fields["A.main"]
    link = fake_123_link(mode="scope")
    link._port.replies[f"QM {number}"] = b"9.9E+37\r"
    with FlukeScopeMeter(link) as meter:
        bare = meter.readings_with_sources()["A.main"]
    assert bare.value is None and not bare.valid and bare.source == "A"


def test_a_reading_made_without_a_value_is_never_valid():
    """The invariant holds for a Reading however it is made, not only on the paths that acquire one."""
    assert not Reading("R1", None, "A", "V").valid
    assert not Reading("R1", None, "A", "V", valid=True).valid
    assert Reading("R1", 1.0, "A", "V").valid


def test_a_slot_whose_unit_alone_changes_is_named_by_what_changed():
    """A slot that keeps its source but changes another field between the two tables still says what moved,
    rather than "A then A" (re-review r2)."""
    before = ReadingInfo(11, True, 1, "V", 2, 0, 1e-3)
    said = _table_change({11: before}, {11: replace(before, unit="A")})
    assert said == "slot 11: unit V then A"
    said = _table_change({11: before}, {11: replace(before, source=2, characteristic=4)})
    assert said == "slot 11: A then B, characteristic 2 then 4"


def test_a_slot_the_meter_does_not_report_is_left_out_of_the_acquisition():
    """A display slot the meter says it has no reading for has no value to return either, so it is not in the
    answer with a source and no number, or a number and no source."""
    link = fake_link(model="fluke190-2ch")
    link._port.replies["QM"] = b"11,1,1,1,2,0,1.0E+00,21,1,2,1,2,0,1.0E+00\r"
    with FlukeScopeMeter(link) as meter:
        readings = meter.readings_with_sources()
    assert sorted(readings) == ["R1", "R2"]
    assert [line for line in link._port.log if line.startswith("QM")] == ["QM", "QM 11", "QM 21", "QM"]


def test_a_slot_the_meter_has_and_leaves_empty_keeps_its_source_and_loses_its_value():
    """The other half of the bench case ruling R5 leaves open: a two-channel meter that has all four displays
    but fills two of them. The table reports those slots and says they are not valid, and their `QM <no>` is
    refused as not available - so the slot is still there, with the source the meter names for it and no value,
    as `readings()` answers it."""
    with meter_for("fluke190-2ch", unavailable=(31, 41)) as meter:
        readings = meter.readings_with_sources()
        assert meter.readings()["R3"] is None

    assert sorted(readings) == ["R1", "R2", "R3", "R4"]
    assert (readings["R3"].value, readings["R3"].source, readings["R3"].unit) == (None, "A", "V")
    assert not readings["R3"].valid and not readings["R4"].valid
    assert readings["R1"].value == pytest.approx(1.0) and readings["R1"].valid


def test_a_model_that_names_its_readings_by_input_answers_them_from_the_name():
    """The 123's reading names already say which input they read, so it is not asked what it is reading, and
    its `QM <no>` reply has neither a unit nor a validity flag to report."""
    link = fake_123_link(mode="scope")
    with FlukeScopeMeter(link) as meter:
        readings = meter.readings_with_sources()
    assert readings["A.main"].source == "A" and readings["B.sub"].source == "B"
    assert readings["A.main"].unit is None and readings["A.main"].valid
    assert "QM" not in link._port.log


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


def test_a_series_ii_unit_code_the_123_lacks_decodes_to_its_name():
    """M1: a Series II's `QM` slot table names units the 123's table has no number for. Chosen by the meter's
    framing, code 4 is `Watt` (reference p. 30), where the 123's decoder, reading the same field, still says
    `unit 4`. A shared code keeps the 123's word, and a code the reference does not list keeps the fallback."""
    for code, name in [(4, "Watt"), (6, "Kelvin"), (8, "hours"), (9, "days"), (19, "dBWatt"),
                       (20, "VAR"), (21, "VA"), (0, "None"), (1, "V"), (2, "A"), (14, "%")]:
        assert parse_reading_table(f"11,1,1,{code},2,0,1.0E-3", framing="190")[0].unit == name
    # a code the reference does not list is still `unit N`
    assert parse_reading_table("11,1,1,22,2,0,1.0E-3", framing="190")[0].unit == "unit 22"
    # the 123's table is unchanged: code 4 is not in it, and its own codes keep their words
    assert parse_reading_table("11,1,1,4,2,0,1.0E-3")[0].unit == "unit 4"
    assert parse_reading_table("11,1,1,1,2,0,1.0E-3")[0].unit == "V"


def test_a_series_ii_waveform_unit_the_123_lacks_decodes_to_its_name():
    """The same table for a Series II waveform administration block (reference p. 66): its y and x unit byte 4
    is `Watt`, read through the 190 framing."""
    admin, _ = split_waveform(SCOPE, framing="190")
    with_unit = bytearray(admin)
    with_unit[1], with_unit[2] = 4, 4        # y_unit, x_unit (the 190 layout: codes at data[1:3])
    decoded = decode_admin(bytes(with_unit), framing="190")
    assert (decoded.y_unit, decoded.x_unit) == ("Watt", "Watt")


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


def test_a_fixed_baud_meter_is_looked_for_at_one_speed_only():
    """The scan-style identify opens the port once, at the meter's own speed, and asks `ID` there and nowhere
    else. `timeout_s` is the scan's own budget (`registry.scan`'s 1.5 s), not a squeeze: what is being pinned
    down is how many speeds are tried, and a 0.05 s budget proved to be a coin toss under a loaded suite,
    because a 45-byte ID line is read a byte at a time."""
    opened: list[int] = []

    def opener(name: str, baud: int, **kwargs) -> FakeFluke190Port:
        opened.append(baud)
        port = FakeFluke190Port()
        port.meter_baud = 1200
        return port

    link = SerialLink("FAKE", profile=PROFILE_190_II, open_port=opener)
    assert link.identify_only(1.5) == "Fluke-190-504;V01.02;2016-05-01;English"
    assert opened == [1200]
    assert [line for line in link._port.log if line.split(" ")[0] == "ID"] == ["ID"]


class SpeedRecordingPort(FakeFluke190Port):
    """The simulated Series II, noting every speed the link sets the host side of the port to. It is the only
    way to see that a fixed-baud link never reaches for 1200: a meter that has one speed hears nothing at
    another one, so its own log would stay empty whatever the link tried."""

    def __init__(self, **port_kwargs):
        self.speeds: list[int] = []
        super().__init__(**port_kwargs)
        self.speeds.clear()         # the port's own opening default is not the link's doing

    def __setattr__(self, name: str, value) -> None:
        if name == "baudrate":
            self.speeds.append(value)
        super().__setattr__(name, value)


# A Series II at a speed that is not 1200. The 2012 reference gives no fixed rate for one - `PC` is "not used
# with 190-series-II", which is why it is reached over USB - so the speed is the bench's own setting (ruling
# T1-b). What must not vary is the link's behaviour: a meter with one speed is opened, looked for and left at
# the profile's speed, and 1200 appears nowhere in that path.
PROFILE_AT_9600 = replace(PROFILE_190_II, transfer_baud=9600)


def test_a_fixed_baud_meter_that_went_silent_is_found_again_at_its_own_speed(monkeypatch):
    """Ruling T1-b in the branch that used to reach for 1200: a resync that found nothing leaves the speed
    uncertain, so `close()` has to recover. It looks for the meter at the profile's speed and only that speed -
    a Series II has no `PC` to bring it back from anywhere else - and closes with the baud restored."""
    opened: list[int] = []

    def opener(name: str, baud: int, **kwargs) -> SpeedRecordingPort:
        opened.append(baud)
        return SpeedRecordingPort(meter_baud=9600)

    link = SerialLink("FAKE", profile=PROFILE_AT_9600, open_port=opener)
    link.open()
    link.exchange("IS", Reply.LINE)
    port = link._port

    port.meter_baud = 2400                                  # unplugged, as far as the host can tell
    with pytest.raises(ScopeTimeout):
        link.resync()                                       # nothing answers: the speed is uncertain
    port.meter_baud = 9600                                  # plugged in again

    recoveries, recover = [], link._recover
    monkeypatch.setattr(link, "_recover", lambda: recoveries.append(1) or recover())
    link.close()

    assert opened == [9600]                                 # opened once, at the profile's speed
    assert recoveries == [1]                                # close() took the recovery branch
    assert port.speeds and set(port.speeds) == {9600}        # and never set the port to another speed
    assert [line for line in port.log if line.split(" ")[0] == "PC"] == []
    assert link.unrestored is None and port.meter_baud == 9600


def test_a_fixed_baud_meter_that_cannot_be_reached_is_reported_at_its_own_speed(caplog):
    """The complaint names the speed the session opened the port at: a Series II that has gone silent is not
    reported as a meter that failed to come back to 1200, a speed it was never at and has no way to change
    to."""
    link = SerialLink("FAKE", profile=PROFILE_AT_9600,
                      open_port=lambda name, baud, **kwargs: SpeedRecordingPort(meter_baud=9600))
    link.open()
    link.exchange("IS", Reply.LINE)
    link._port.meter_baud = 2400
    with pytest.raises(ScopeTimeout):
        link.resync()
    with caplog.at_level(logging.WARNING, logger="metrideck.instruments.fluke.link"):
        link.close()

    assert link.unrestored == "no reply proved the meter is at 9600 baud"
    assert "9600 baud" in caplog.text and "1200" not in caplog.text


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
        with pytest.raises(ValueError, match='channel must be "R1" or "R2" or "R3" or "R4", not \'C\''):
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
        assert two.identity.startswith("FLUKE 190-202;V11.46;")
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


def test_sim190_ps_keeps_node_17_unchanged():
    link = fake_link()
    nodes = parse_setup(link.exchange("QS", Reply.SETUP))
    block = build_setup([SetupNode(17, b"\x00\x02\x00\x99\x99\xb1", last=False), *nodes])
    link.program_setup(block)
    assert link.exchange("QS", Reply.SETUP) == block
