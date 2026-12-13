"""Fluke decoders, tested against replies recorded from a real Fluke 123 (firmware V02.04)."""
import json
import struct
import zlib
from datetime import datetime
from importlib.resources import files

from pathlib import Path

import numpy as np
import pytest

from metrideck.errors import FlukeRejected, ProtocolError
from metrideck.instruments.fluke.codec import (
    ACK_TEXT,
    ERROR_BITS,
    STATUS_BITS,
    UNIT_CODES,
    UNIT_CODES_190,
    SampleBlock,
    build_setup,
    decode_admin,
    decode_epson,
    decode_samples,
    edit_setup,
    explain_error,
    parse_reading,
    parse_setup,
    png_bytes,
    sample_mask,
    setup_text,
    split_waveform,
    status_flags,
)

SIM = files("metrideck.instruments.fluke") / "sim_data/123"
MANIFEST = json.loads((SIM / "manifest.json").read_text(encoding="utf-8"))


def data(name):
    return (SIM / name).read_bytes()


def decoded(name):
    admin, samples = split_waveform(data(name))
    return decode_admin(admin), decode_samples(samples)


def flip_byte(raw, index):
    out = bytearray(raw)
    out[index] ^= 1
    return bytes(out)


def block(header, body):
    return b"#0" + bytes([header]) + len(body).to_bytes(2, "big") + body + bytes([sum(body) % 256])


def admin_body(stamp=b"19950101062213", misc=0x80, process=1, result=1):
    def number(mantissa, exponent):
        return mantissa.to_bytes(2, "big", signed=True) + exponent.to_bytes(1, "big", signed=True)

    return (bytes([process, result, misc, 1, 7])
            + number(2, -1) + number(-4, -6) + number(5, -4) + number(2, -6) + stamp)


def samples_body(fmt, markers, count, values):
    width, signed = fmt & 7, bool(fmt & 0x80)

    def word(n):
        return n.to_bytes(width, "big", signed=signed)

    return (bytes([fmt]) + b"".join(map(word, markers)) + count.to_bytes(2, "big")
            + b"".join(map(word, values)))


SAMPLES = samples_body(0x82, (100, -100, -32767), 3, (-5, 0, 5))


# ---- readings, errors, status ---------------------------------------------------------------------

def test_parse_reading():
    assert parse_reading("89.6E-03") == pytest.approx(0.0896)
    assert parse_reading("-10.9E-03") == pytest.approx(-0.0109)
    assert parse_reading("9.9E+37") is None


def test_parse_reading_negative_off_scale_is_none_too():
    # the meter answered -9.9E+37 to QM 11 below range (manifest, trend_sweep step 5)
    assert parse_reading("-9.9E+37") is None


@pytest.mark.parametrize("text", ["", "volts", "nan"])
def test_parse_reading_rejects_garbage(text):
    with pytest.raises(ProtocolError, match="reading"):
        parse_reading(text)


def test_explain_error_names_state_problem():
    assert "present state" in explain_error(8)
    assert explain_error(0) == "no error"


def test_explain_error_joins_bits_and_keeps_unknown_ones():
    assert explain_error(34) == f"{ERROR_BITS[2]}; {ERROR_BITS[32]}"
    assert explain_error(128) == "unknown error bit 128"
    assert sorted(ERROR_BITS) == [1, 2, 4, 8, 16, 32, 64, 512, 16384]
    assert sorted(ACK_TEXT) == [1, 2, 3, 4]
    assert ACK_TEXT[3] == "synchronization error"


def test_status_flags_from_recorded_word():
    # 13416 as recorded; bit 1024 is set by the meter but not named in the manual
    assert status_flags(13416) == ["AutoRanging", "Battery connected", "Power adapter connected",
                                   "Triggered", "Instrument on"]
    assert status_flags(0) == []
    assert STATUS_BITS[1] == "Maintenance mode" and STATUS_BITS[8192] == "Instrument on"


def test_unit_codes():
    assert UNIT_CODES == {1: "V", 2: "A", 3: "Ω", 5: "F", 7: "s", 10: "Hz", 11: "°", 12: "°C", 13: "°F",
                          14: "%", 15: "dBm50", 16: "dBm600", 17: "dBV", 18: "dBA"}


def test_series_ii_unit_codes_add_the_190s_own_units_and_keep_the_123s():
    """M1: the Series II's `QM` and waveform unit tables (reference pp. 30, 66) name units the 123's has no
    number for. The Series II table is the 123's plus those codes, so a shared code keeps the 123's word (code
    1 is `V`, which the existing 190 tests already read) and only the codes the 123 lacks get the reference's
    name. The 123's own table is untouched."""
    assert UNIT_CODES_190 == {**UNIT_CODES, 0: "None", 4: "Watt", 6: "Kelvin", 8: "hours", 9: "days",
                              19: "dBWatt", 20: "VAR", 21: "VA"}
    # the 123's table stays exactly as it was, and it has no number for these
    for code in (0, 4, 6, 8, 9, 19, 20, 21):
        assert code not in UNIT_CODES


def test_a_series_ii_waveform_unit_the_123_lacks_decodes_to_its_name():
    """A 190 Series II waveform administration block names its y and x unit by the Series II table: code 4 is
    `Watt`, where the 123's decoder, reading the same byte, still says `unit 4`."""
    admin, _ = split_waveform(data("qw11_scope.bin"))
    shared = bytearray(admin)
    shared[3], shared[4] = 4, 4        # y_unit, x_unit (the 123 layout: codes at data[3:5])
    assert (decode_admin(bytes(shared)).y_unit, decode_admin(bytes(shared)).x_unit) == ("unit 4", "unit 4")


def test_rejected_error_keeps_its_parts():
    error = FlukeRejected("QM 13", 2, 0, "no error")
    assert isinstance(error, ProtocolError)
    assert (error.command, error.ack, error.error_word, error.explanation) == ("QM 13", 2, 0, "no error")
    assert str(error) == "Fluke QM 13 rejected (acknowledge 2): no error"
    unread = FlukeRejected("ID", 4, None, "the error word could not be read")
    assert unread.error_word is None and "could not be read" in str(unread)


# ---- waveforms ------------------------------------------------------------------------------------

@pytest.mark.parametrize("name", sorted(MANIFEST["waveforms"]))
def test_every_recorded_waveform_matches_the_manifest(name):
    want = MANIFEST["waveforms"][name]
    a, s = decoded(name)
    assert (a.process, a.result, a.dc) == (want["trace_process"], want["trace_result"], want["dc_coupled"])
    assert (a.y_unit, a.x_unit) == (UNIT_CODES[want["y_unit_code"]], UNIT_CODES[want["x_unit_code"]])
    assert [a.y_zero, a.x_zero, a.y_resolution, a.x_resolution] == pytest.approx(
        [want["y_zero"], want["x_zero"], want["y_resolution"], want["x_resolution"]])
    assert a.stamp == datetime.strptime(want["stamp"], "%Y%m%d%H%M%S")
    assert (s.signed, s.minmax, s.width) == (want["signed"], want["minmax"], want["width"])
    assert {"overload": s.overload, "underload": s.underload, "invalid": s.invalid} == want["markers"]
    assert s.values.dtype == np.int64
    assert len(s.values) == want["n_values"] == want["count_field"] * (2 if s.minmax else 1)
    for marker in ("overload", "underload", "invalid"):
        assert int((s.values == getattr(s, marker)).sum()) == want[f"n_{marker}"]


def test_recorded_scope_trace_decodes():
    a, s = decoded("qw11_scope.bin")
    assert (a.result, a.y_unit, a.x_unit) == (1, "V", "s")
    assert a.x_resolution > 0 and len(s.values) >= 500 and not s.minmax
    assert not a.is_trend and not a.is_envelope


def test_recorded_trend_trace_is_minmax_pairs():
    a, s = decoded("qw10_trend.bin")
    assert a.is_trend and s.minmax and s.width == 1 and len(s.values) % 2 == 0
    assert s.invalid in s.values.tolist()          # unfilled points present
    assert sample_mask(s, trend=True).sum() < len(s.values)
    assert not a.dc                                # TrendPlot A reports no DC bit; decoded as sent


@pytest.mark.parametrize("name,real", [
    ("qw11_scope.bin", 1000),            # in range
    ("qw11_sweep_08.bin", 961),          # signed values at and below the underload number
    ("qw11_sweep_09.bin", 3),
    ("qw11_sweep_12.bin", 0),
    ("qw10_sweep_08.bin", 287),          # unsigned min/max clipping at 18
    ("qw10_sweep_12.bin", 0),
    ("qw10_trend_sweep_12.bin", 221),
    ("qw10_trend_long.bin", 296),
])
def test_mask_on_recorded_underload_sweeps(name, real):
    a, s = decoded(name)
    mask = sample_mask(s, trend=a.is_trend)
    assert int(mask.sum()) == real
    if real:
        assert s.underload < s.values[mask].min() and s.values[mask].max() < s.overload


def test_signed_values_below_the_underload_number_are_not_samples():
    _, s = decoded("qw11_sweep_09.bin")
    below = s.values < s.underload
    assert below.any() and not sample_mask(s, trend=False)[below].any()


def test_trend_zero_is_underload():
    # recorded: TrendPlot zeros appear exactly while the meter's reading is off scale (9.9E+37)
    a, s = decoded("qw10_trend_sweep_12.bin")
    zeros = s.values == 0
    assert a.is_trend and s.underload == 0 and zeros.sum() == 189
    assert not sample_mask(s, trend=True)[zeros].any()
    synthetic = SampleBlock(False, True, 1, 250, 0, 255, np.array([0, 5, 255, 250]))
    assert sample_mask(synthetic, trend=True).tolist() == [False, True, False, False]
    assert sample_mask(synthetic, trend=False).tolist() == [False, True, False, False]


def test_mask_limits_are_not_samples_and_invalid_may_lie_inside_them():
    s = SampleBlock(True, False, 2, 100, -100, 7, np.array([-101, -100, -99, 7, 99, 100, 101]))
    assert sample_mask(s, trend=False).tolist() == [False, False, True, False, True, False, False]


@pytest.mark.parametrize("header", [0, 128])
def test_admin_only_reply(header):
    admin, samples = split_waveform(block(header, admin_body()) + b"\r")
    assert samples is None
    a = decode_admin(admin)
    assert a.stamp == datetime(1995, 1, 1, 6, 22, 13) and a.dc
    assert (a.y_zero, a.x_zero, a.y_resolution, a.x_resolution) == pytest.approx((0.2, -4e-6, 5e-4, 2e-6))


@pytest.mark.parametrize("header", [1, 128, 129])     # the manual allows all three for samples
def test_values_only_reply(header):
    admin, samples = split_waveform(block(header, SAMPLES) + b"\r")
    assert admin is None
    s = decode_samples(samples)
    assert s.signed and not s.minmax and s.values.tolist() == [-5, 0, 5]
    assert (s.overload, s.underload, s.invalid) == (100, -100, -32767)


def test_admin_flags_and_unreadable_stamp():
    a = decode_admin(admin_body(stamp=b"??????????????", misc=0, process=3, result=2))
    assert a.stamp is None and not a.dc and a.is_trend and a.is_envelope
    assert decode_admin(admin_body(stamp=b"19951301000000")).stamp is None     # month 13


def test_split_waveform_rejects_checksum_and_truncation():
    raw = data("qw11_scope.bin")
    with pytest.raises(ProtocolError, match="checksum"):
        split_waveform(flip_byte(raw, -3))
    with pytest.raises(ProtocolError, match="truncated"):
        split_waveform(raw[:-4])


def test_every_cut_of_a_recorded_waveform_is_reported_as_truncated():
    raw = data("qw10_trend.bin")
    for end in range(len(raw)):
        with pytest.raises(ProtocolError, match="truncated"):
            split_waveform(raw[:end])


@pytest.mark.parametrize("payload,match", [
    (b"#1" + block(0, admin_body())[2:] + b"\r", "header"),
    (block(2, admin_body()) + b"\r", "header"),
    (block(0, admin_body()) + b";" + block(129, SAMPLES) + b"\r", "separator"),
    (block(0, admin_body()) + b"," + block(0, SAMPLES) + b"\r", "header"),
    (block(129, SAMPLES) + b"," + block(129, SAMPLES) + b"\r", "header"),
    (block(129, SAMPLES) + b"\r\r", "trailing"),
    (block(0, admin_body()) + b"," + block(129, SAMPLES) + b"x", "terminator"),
])
def test_split_waveform_rejects_bad_framing(payload, match):
    with pytest.raises(ProtocolError, match=match):
        split_waveform(payload)


def test_decode_admin_rejects_wrong_length():
    with pytest.raises(ProtocolError, match="length"):
        decode_admin(admin_body()[:-1])


@pytest.mark.parametrize("body,match", [
    (b"", "format"),
    (b"\x80" + SAMPLES[1:], "format"),                           # width 0
    (bytes([0x8A]) + SAMPLES[1:], "format"),                     # undefined format bit
    (SAMPLES[:5], "format"),                                     # cut inside the markers
    (SAMPLES[:-1], "count"),
    (samples_body(0x41, (238, 18, 0), 4, (1, 2, 3, 4)), "count"),  # min/max counts pairs: needs 8
    (samples_body(0xC2, (14070, -14087, -32767), 2, (-1, 1)), "sample count does not match"),  # signed min/max
])
def test_decode_samples_rejects_malformed_blocks(body, match):
    with pytest.raises(ProtocolError, match=match):
        decode_samples(body)


# ---- setup ----------------------------------------------------------------------------------------

def test_recorded_setup_parses_with_text():
    nodes = parse_setup(data("qs_scope.bin"))
    assert nodes[-1].last and len(nodes) >= 20
    assert [n.last for n in nodes].count(True) == 1 and nodes[-1].id == 130
    assert (nodes[0].id, nodes[0].data) == (120, b"\x00\x00")
    assert "500mV" in setup_text(nodes).split()
    assert "TREND" in setup_text(parse_setup(data("qs_trend.bin")))


def test_setup_text_is_the_printable_runs_of_the_text_node():
    assert setup_text(parse_setup(data("qs_trend.bin"))) == "A:V B:V TREND"
    assert setup_text([]) == ""


def test_setup_text_keeps_the_micro_sign():
    assert "T:500µs" in setup_text(parse_setup(data("qs_scope.bin"))).split()


def test_setup_checksum_error_names_node():
    raw = data("qs_scope.bin")
    with pytest.raises(ProtocolError, match="node 120"):
        parse_setup(flip_byte(raw, 6))                  # first data byte of the first node (id 120)


def test_every_cut_of_a_recorded_setup_is_rejected():
    raw = data("qs_trend.bin")
    for end in range(len(raw)):
        with pytest.raises(ProtocolError, match="truncated"):
            parse_setup(raw[:end])


@pytest.mark.parametrize("change,match", [
    (lambda raw: b"#1" + raw[2:], "#0"),
    (lambda raw: raw[:2] + b"\x21" + raw[3:], "header"),
    (lambda raw: raw[:-1] + b"x", "end"),
    (lambda raw: raw + b"\r", "end"),
])
def test_setup_rejects_bad_framing(change, match):
    with pytest.raises(ProtocolError, match=match):
        parse_setup(change(data("qs_scope.bin")))


def test_build_setup_round_trips_every_recorded_block():
    tests_fluke = Path(__file__).resolve().parent
    blocks = sorted((tests_fluke / "setup_map").rglob("*.bin")) + sorted(
        (tests_fluke / "fixtures").rglob("qs*.bin")
    )
    assert blocks
    for path in blocks:
        raw = path.read_bytes()
        assert build_setup(parse_setup(raw)) == raw


def test_edit_setup_changes_one_node_and_its_checksum():
    raw = (Path(__file__).resolve().parent / "fixtures/199c/qs_scope_1ms.bin").read_bytes()
    new_value = bytes.fromhex("00000018fc")
    orig_nodes = parse_setup(raw)
    orig_111 = next(node.data for node in orig_nodes if node.id == 111)
    assert orig_111 != new_value
    edited = edit_setup(raw, {111: new_value})
    new_nodes = parse_setup(edited)
    assert len(new_nodes) == len(orig_nodes)
    for orig, updated in zip(orig_nodes, new_nodes):
        assert (updated.id, updated.last) == (orig.id, orig.last)
        if orig.id == 111:
            assert updated.data == new_value
        else:
            assert updated.data == orig.data


def test_edit_setup_refuses_unknown_node():
    raw = data("qs_scope.bin")
    with pytest.raises(ValueError, match="999"):
        edit_setup(raw, {999: b"\x00"})


# ---- screen ---------------------------------------------------------------------------------------

def read_png(png):
    """(width, height, bit depth, colour type, unfiltered rows) of a PNG, checking every CRC."""
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    chunks, i = {}, 8
    while i < len(png):
        length, = struct.unpack(">I", png[i:i + 4])
        kind, body = png[i + 4:i + 8], png[i + 8:i + 8 + length]
        assert struct.unpack(">I", png[i + 8 + length:i + 12 + length])[0] == zlib.crc32(kind + body)
        chunks[kind] = chunks.get(kind, b"") + body
        i += 12 + length
    assert list(chunks) == [b"IHDR", b"IDAT", b"IEND"]
    width, height, depth, colour = struct.unpack(">IIBB", chunks[b"IHDR"][:10])
    raw = np.frombuffer(zlib.decompress(chunks[b"IDAT"]), np.uint8).reshape(height, -1)
    assert not raw[:, 0].any()                          # filter type 0 on every row
    return width, height, depth, colour, raw[:, 1:]


def band(columns):
    n = len(columns)
    return b"\x1b*\x04" + bytes([n % 256, n // 256]) + bytes(columns) + b"\r\n"


def test_epson_screen_decodes_to_240_square():
    img = decode_epson(data("qp0.bin"))
    assert img.shape == (240, 240) and 0.02 < img.mean() < 0.6
    assert img.dtype == bool
    assert png_bytes(img).startswith(b"\x89PNG\r\n\x1a\n")


def test_epson_bands_are_columns_msb_at_top_and_cropped():
    first = [0x80, 0x01, 0x1B] + [0] * 255              # 258 columns (nH = 1), with an ESC as data
    payload = b"9,\x1b@\x1b3\x18" + band(first) + band([0xFF]) + b"\x0c\x1b@"
    img = decode_epson(payload, width=3, height=16)
    assert img.shape == (16, 3)                         # the short second band is padded with white
    assert np.argwhere(img[:8]).tolist() == [[0, 0], [3, 2], [4, 2], [6, 2], [7, 1], [7, 2]]
    assert np.argwhere(img[8:]).tolist() == [[row, 0] for row in range(8)]


@pytest.mark.parametrize("payload,match", [
    (b"\x1b@" + band([1]), "length"),
    (b"9,\x1b@\x1bZ" + band([1]), "unexpected"),
    (b"9,\x1b*\x04\x04\x00\x01", "truncated"),          # band cut short
    (b"9,\x1b*\x04", "truncated"),                      # band header cut short
    (b"9,\x1b@\x0c\x1b@", "truncated"),                 # no bands at all
    (b"9," + band([1]), "truncated"),                   # narrower than the requested image
])
def test_epson_rejects_bad_streams(payload, match):
    with pytest.raises(ProtocolError, match=match):
        decode_epson(payload, width=2, height=8)


def test_epson_rejects_a_recorded_screen_cut_before_the_last_band():
    raw = data("qp0.bin")
    with pytest.raises(ProtocolError, match="truncated"):
        decode_epson(raw[:-300])


def test_png_is_black_ink_on_white():
    image = np.zeros((3, 10), bool)
    image[0, 0] = image[1, 9] = image[2, 4] = True
    width, height, depth, colour, rows = read_png(png_bytes(image))
    assert (width, height, depth, colour) == (10, 3, 1, 0)
    pixels = np.unpackbits(rows, axis=1)[:, :10]        # 1 = white
    assert (pixels == ~image).all()
