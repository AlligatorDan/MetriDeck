"""Unit tests for OpenLCR protocol parsing and framing helpers."""
from __future__ import annotations

import pytest

from metrideck.errors import DsoError, ProtocolError
from metrideck.instruments.openlcr.protocol import (
    HIST_HEADER,
    MATCH_HEADER,
    MEAS_HEADER,
    OpenLcrError,
    format_bias_arg,
    format_freq_arg,
    format_level_arg,
    format_meas_row,
    format_range_arg,
    parse_bmp_end,
    parse_bmp_header,
    parse_hist_rows,
    parse_idn,
    parse_log_rows,
    parse_match_rows,
    parse_meas_row,
    parse_syst_err,
)


def test_parse_idn_valid_and_future_versions() -> None:
    ident = parse_idn("FNIRSI,LC1020E,0,OpenLCR v1.0.0\r\n")
    assert ident.vendor == "FNIRSI"
    assert ident.model == "LC1020E"
    assert ident.serial == "0"
    assert ident.firmware == "OpenLCR v1.0.0"

    future = parse_idn("FNIRSI,LC1020E,42,OpenLCR v2.1.3")
    assert future.firmware == "OpenLCR v2.1.3"
    assert future.to_dict()["serial"] == "42"


@pytest.mark.parametrize(
    "bad_idn",
    [
        "",
        "FNIRSI,LC1020E,0",
        "HANTEK,DSO2D15,0,1.0.0",
        "FNIRSI,LC1020E,0,Stock v1.0",
        "FNIRSI,OTHER,0,OpenLCR v1.0.0",
    ],
)
def test_parse_idn_rejects_malformed(bad_idn: str) -> None:
    with pytest.raises(ProtocolError):
        parse_idn(bad_idn)


def test_parse_meas_row_stable_and_open_and_sentinels() -> None:
    row = parse_meas_row(
        "135.109,120,stable,Z,1.01857e+01,Ohm,ESR,1.01858e+01,Ohm,1.01857e+01,-4.58030e-03\r\n"
    )
    assert row.t_s == pytest.approx(135.109)
    assert row.freq_hz == 120
    assert row.is_stable
    assert not row.is_open
    assert row.param == "Z"
    assert row.value == pytest.approx(10.1857)
    assert row.unit == "Ohm"
    assert row.sec_param == "ESR"
    assert row.sec_value == pytest.approx(10.1858)
    assert row.z_ohm == pytest.approx(10.1857)
    assert row.theta_deg == pytest.approx(-4.58030e-3)
    assert row.to_dict()["freq_hz"] == 120

    open_row = parse_meas_row(
        "140.000,1000,open,Z,9.91e+37,Ohm,ESR,9.91e+37,Ohm,9.91e+37,nan"
    )
    assert open_row.is_open
    assert not open_row.is_stable
    assert open_row.value is None
    assert open_row.sec_value is None
    assert open_row.z_ohm is None
    assert open_row.theta_deg is None

    roundtrip = parse_meas_row(format_meas_row(open_row))
    assert roundtrip.is_open
    assert roundtrip.value is None


def test_parse_meas_row_err_and_malformed() -> None:
    with pytest.raises(OpenLcrError) as exc_info:
        parse_meas_row("ERR -221,not measuring (HOLD, ESR meter, sweep or calibration)")
    assert isinstance(exc_info.value, ProtocolError)
    assert isinstance(exc_info.value, DsoError)
    assert exc_info.value.code == -221

    with pytest.raises(ProtocolError):
        parse_meas_row(MEAS_HEADER)

    with pytest.raises(ProtocolError):
        parse_meas_row("1.0,1000,stable,Z,10.0,Ohm")

    with pytest.raises(ProtocolError):
        parse_meas_row("1.0,notanint,stable,Z,10.0,Ohm,ESR,1.0,Ohm,10.0,0.0")


def test_parse_syst_err() -> None:
    assert parse_syst_err("0,No error\r\n") == (0, "No error")
    assert parse_syst_err("-221,Settings conflict") == (-221, "Settings conflict")
    with pytest.raises(ProtocolError):
        parse_syst_err("bad reply")


def test_format_arg_helpers() -> None:
    assert format_freq_arg(100) == "100"
    assert format_freq_arg(120) == "120"
    assert format_freq_arg(1000) == "1K"
    assert format_freq_arg(10000) == "10K"
    assert format_freq_arg(100000) == "100K"
    assert format_freq_arg("1k") == "1K"
    assert format_freq_arg("auto") == "AUTO"
    assert format_freq_arg(5500) == "5500"

    for bad in ("1kHz", "100Hz", "", 0, -100, True):
        with pytest.raises(ValueError):
            format_freq_arg(bad)  # type: ignore[arg-type]

    assert format_level_arg(0.1) == "0.1"
    assert format_level_arg("0.3") == "0.3"
    assert format_level_arg("auto") == "AUTO"
    with pytest.raises(ValueError):
        format_level_arg(0.5)

    assert format_range_arg("1k") == "1K"
    with pytest.raises(ValueError):
        format_range_arg("1000")

    assert format_bias_arg(True) == "1"
    assert format_bias_arg(False) == "0"
    assert format_bias_arg("auto") == "AUTO"


def test_bmp_and_block_parsers() -> None:
    assert parse_bmp_header("##OLCR-BMP 153666##") == 153666
    parse_bmp_end("##OLCR-BMP-END##")

    with pytest.raises(OpenLcrError):
        parse_bmp_header("ERR -221,busy")
    with pytest.raises(ProtocolError):
        parse_bmp_header("NOT-A-HEADER")
    with pytest.raises(ProtocolError):
        parse_bmp_end("##WRONG##")

    assert parse_log_rows([]) == []
    log_rows = parse_log_rows([
        MEAS_HEADER,
        "10.0,1000,stable,C,1.0e-4,F,ESR,4.5e-1,Ohm,1.65e+0, -7.4e+1",
    ])
    assert len(log_rows) == 1
    assert log_rows[0].value == pytest.approx(1e-4)

    match_rows = parse_match_rows([MATCH_HEADER, "1,1.01803e+01,Ohm,"])
    assert match_rows == [{"part": 1, "value": pytest.approx(10.1803), "unit": "Ohm", "set": ""}]

    hist_rows = parse_hist_rows([HIST_HEADER, "0.5,R,1000,10.1,10.0,10.2,Ohm,0"])
    assert hist_rows == [{
        "ago_s": pytest.approx(0.5),
        "kind": "R",
        "freq_hz": 1000,
        "mean": pytest.approx(10.1),
        "min": pytest.approx(10.0),
        "max": pytest.approx(10.2),
        "unit": "Ohm",
        "after_off": 0,
    }]


@pytest.mark.parametrize("count", [0, 16 * 1024 * 1024 + 1])
def test_a_screen_image_of_an_impossible_size_is_refused(count) -> None:
    with pytest.raises(ProtocolError, match="byte count"):
        parse_bmp_header(f"##OLCR-BMP {count}##")


def test_a_reading_at_0_hz_is_refused() -> None:
    with pytest.raises(ProtocolError, match="freq_hz"):
        parse_meas_row("135.1,0,stable,Z,1.0e+01,Ohm,ESR,1.0e+01,Ohm,1.0e+01,-4.5e-03")
