"""Tests for Phase 3A-3 external capture importers (CSV dialects, Rigol RG01, Tektronix WFM#003, Siglent WAVEDESC)."""
from __future__ import annotations

import struct

import numpy as np
import pytest

from metrideck.importers import (
    ImportFormatError,
    build_rigol_rg01_bin,
    build_tek_wfm003,
    detect_import_format,
    import_capture,
)
from metrideck.instruments.scpi_scopes.siglent_hd import WaveDesc, pack_wavedesc
from metrideck.waveform import Capture, Trace


def _sine(n: int = 2000, freq: float = 1000.0, srate: float = 400_000.0, amp: float = 1.0) -> np.ndarray:
    t = np.arange(n, dtype=np.float64) / srate
    return amp * np.sin(2.0 * np.pi * freq * t)


# ---- CSV dialects --------------------------------------------------------------------------------

def test_import_csv_rigol_dialect(tmp_path):
    n = 1000
    inc = 5e-6  # 200 kSa/s
    start = -2.5e-3
    v1 = _sine(n, freq=1000.0, srate=1.0 / inc, amp=1.0)
    v2 = _sine(n, freq=2000.0, srate=1.0 / inc, amp=0.5)
    lines = ["X,CH1,CH2,Start,Increment", f"Sequence,Volt,Volt,{start:.6e},{inc:.6e}"]
    for i in range(n):
        lines.append(f"{i},{v1[i]:.6f},{v2[i]:.6f},")
    p = tmp_path / "rigol_export.csv"
    p.write_text("\n".join(lines), encoding="utf-8")

    imp = import_capture(p)
    assert imp.format == "csv"
    assert imp.settings["Vendor"] == "Rigol"
    assert set(imp.capture.traces) == {1, 2}
    assert imp.capture.ch1.srate == pytest.approx(200_000.0, rel=1e-6)
    assert imp.capture.ch1.trigger_index == 500
    assert imp.capture.ch1.vpp() == pytest.approx(2.0, abs=0.02)
    assert imp.capture.ch2.freq() == pytest.approx(2000.0, rel=0.02)


def test_import_csv_siglent_dialect_and_multichannel_metadata(tmp_path):
    n = 1000
    dt = 2.5e-6  # 400 kSa/s
    t = (np.arange(n) - n // 2) * dt
    v1 = _sine(n, freq=1000.0, srate=1.0 / dt, amp=1.5)
    v2 = _sine(n, freq=2000.0, srate=1.0 / dt, amp=0.5)
    lines = [
        "Record Length,1000",
        f"Sample Interval,{dt:.6e}",
        "Vertical Scale,1.0,0.5",
        "Vertical Offset,0.0,0.2",
        "Second,C1,C2",
    ]
    for ti, a, b in zip(t, v1, v2):
        lines.append(f"{ti:.8e},{a:.6f},{b:.6f}")
    p = tmp_path / "siglent.csv"
    p.write_text("\n".join(lines), encoding="utf-8")

    imp = import_capture(p)
    assert imp.format == "csv"
    assert set(imp.capture.traces) == {1, 2}
    assert imp.capture.ch1.vdiv == pytest.approx(1.0)
    assert imp.capture.ch2.vdiv == pytest.approx(0.5)
    assert imp.capture.ch2.offset == pytest.approx(0.2)
    assert imp.capture.ch1.srate == pytest.approx(400_000.0, rel=1e-5)
    assert imp.capture.ch1.vpp() == pytest.approx(3.0, abs=0.02)
    assert imp.capture.ch1.trigger_index == 500


def test_import_csv_tektronix_european_locale_and_metrideck(tmp_path):
    # Tektronix 5-column inline CSV with Model Number (M4)
    n = 500
    dt = 1e-5  # 100 kSa/s
    t = (np.arange(n) - 250) * dt
    v = _sine(n, freq=1000.0, srate=1.0 / dt, amp=2.0)
    tek_rows = [
        f"Record Length,{n},Points,{t[0]:.6e},{v[0]:.6f}",
        f"Sample Interval,{dt:.6e},s,{t[1]:.6e},{v[1]:.6f}",
        f"Trigger Point,250,Samples,{t[2]:.6e},{v[2]:.6f}",
        f"Model Number,MSO24,,{t[3]:.6e},{v[3]:.6f}",
        f"Source,CH2,,{t[4]:.6e},{v[4]:.6f}",
        f"Vertical Scale,1.0,V,{t[5]:.6e},{v[5]:.6f}",
    ]
    for i in range(6, n):
        tek_rows.append(f",,,{t[i]:.6e},{v[i]:.6f}")
    p_tek = tmp_path / "tek.csv"
    p_tek.write_text("\n".join(tek_rows), encoding="utf-8")

    imp_tek = import_capture(p_tek)
    assert imp_tek.settings["Vendor"] == "Tektronix"
    assert imp_tek.settings["Model"] == "MSO24"
    assert set(imp_tek.capture.traces) == {2}
    assert imp_tek.capture.ch2.trigger_index == 250
    assert imp_tek.capture.ch2.vpp() == pytest.approx(4.0, abs=0.05)

    # European locale: semicolon delimiter + decimal comma (M4)
    eu_lines = ["Time (ms);CH1"] + [
        f"{ti * 1e3:.6f}".replace(".", ",") + ";" + f"{vi:.6f}".replace(".", ",")
        for ti, vi in zip(t, v)
    ]
    p_eu = tmp_path / "european.csv"
    p_eu.write_text("\n".join(eu_lines), encoding="utf-8")
    imp_eu = import_capture(p_eu)
    assert imp_eu.capture.ch1.srate == pytest.approx(100_000.0, rel=1e-3)
    assert imp_eu.capture.ch1.vpp() == pytest.approx(4.0, abs=0.05)

    # L-5: standard comma CSV with a stray ';' in a header comment stays comma-delimited
    semi_hdr = ["Model,SDS804X;rev2", "Second,C1"] + [f"{ti:.8e},{vi:.6f}" for ti, vi in zip(t, v)]
    p_sh = tmp_path / "semi_header.csv"
    p_sh.write_text("\n".join(semi_hdr), encoding="utf-8")
    imp_sh = import_capture(p_sh)
    assert imp_sh.capture.ch1.srate == pytest.approx(100_000.0, rel=1e-3)
    assert imp_sh.capture.ch1.vpp() == pytest.approx(4.0, abs=0.05)

    # Generic / MetriDeck to_csv() round-trip
    orig = Capture(
        traces={
            1: Trace(1, v, 1.0 / dt, 1.0, 0.0, trigger_offset=250),
            2: Trace(2, -0.5 * v, 1.0 / dt, 0.5, 0.0, trigger_offset=250),
        },
        triggered=True,
    )
    p_md = tmp_path / "metrideck_out.csv"
    orig.to_csv(p_md)
    imp_md = import_capture(p_md)
    assert set(imp_md.capture.traces) == {1, 2}
    assert np.allclose(imp_md.capture.ch1.volts, v, atol=1e-4)
    assert imp_md.capture.ch1.trigger_index == 250


# ---- Binary importers: Rigol RG01 .bin, Tektronix WFM#003, Siglent WAVEDESC ----------------------

def test_import_rigol_rg01_bin_and_ds1000z_explicit_rejection(tmp_path):
    """C1: official Rigol RG01 .bin (16B+140B+16B+f32) imports cleanly; unsupported DS1000Z .wfm raises cleanly."""
    srate = 400_000.0
    v1 = _sine(2000, freq=1000.0, srate=srate, amp=1.0)
    v3 = _sine(2000, freq=2000.0, srate=srate, amp=0.5)

    p_rg01 = tmp_path / "dho804.bin"
    p_rg01.write_bytes(build_rigol_rg01_bin({1: v1, 3: v3}, srate=srate, model="DHO804:DHO8A0001"))
    assert detect_import_format(p_rg01) == "rigol-wfm"

    imp = import_capture(p_rg01)
    assert imp.format == "rigol-wfm"
    assert imp.settings["Model"] == "DHO804"
    assert set(imp.capture.traces) == {1, 3}
    assert imp.capture.ch1.srate == pytest.approx(srate, rel=1e-6)
    assert imp.capture.ch1.trigger_index == 1000
    assert np.allclose(imp.capture.ch1.volts, v1, atol=1e-5)
    assert imp.capture.ch3.freq() == pytest.approx(2000.0, rel=0.02)

    # Real DS1000Z magic must NOT be misparsed — must fail clearly with ImportFormatError!
    p_ds = tmp_path / "ds1054z.wfm"
    p_ds.write_bytes(b"\x01\xff\xff\xff" + b"\x00" * 512)
    with pytest.raises(ImportFormatError, match="DS1000Z.*not yet supported"):
        import_capture(p_ds)

    # L-2: empty RG01 data buffer (buf_size=0) must be rejected, never imported as a 0-point capture
    rg_empty = bytearray(build_rigol_rg01_bin({1: v1[:10]}, srate=srate))
    # File header (16B) + waveform header (140B) = data header at offset 156; buffer_size is u64 at +8 -> offset 164
    struct.pack_into("<Q", rg_empty, 164, 0)
    p_empty = tmp_path / "rg01_empty.bin"
    p_empty.write_bytes(bytes(rg_empty[:172]))
    struct.pack_into("<Q", rg_empty, 4, 172)
    p_empty.write_bytes(bytes(rg_empty[:172]))
    with pytest.raises(ImportFormatError):
        import_capture(p_empty)

    # L-3: non-finite (NaN/Inf) samples in Rigol RG01 are rejected
    v_nan = v1[:32].copy()
    v_nan[5] = np.nan
    p_nan = tmp_path / "rg01_nan.bin"
    p_nan.write_bytes(build_rigol_rg01_bin({1: v_nan}, srate=srate))
    with pytest.raises(ImportFormatError, match="non-finite"):
        import_capture(p_nan)

    # Nit: CHAN2 label recognized as CH2
    rg_chan = bytearray(build_rigol_rg01_bin({1: v1[:64]}, srate=srate))
    rg_chan[16 + 112 : 16 + 128] = b"CHAN2".ljust(16, b"\x00")
    p_chan = tmp_path / "rg01_chan2.bin"
    p_chan.write_bytes(bytes(rg_chan))
    assert set(import_capture(p_chan).capture.traces) == {2}


@pytest.mark.parametrize("endian,data_type", [("<", 0), (">", 4)])
def test_import_tektronix_wfm003_and_legacy_rejection(tmp_path, endian, data_type):
    """H2: WFM#003 parses LE int16 & BE float32 with label channel; WFM#001/002 & bpp mismatch rejected."""
    srate = 500_000.0
    v = _sine(2000, freq=1000.0, srate=srate, amp=1.25)
    p = tmp_path / f"tek_{data_type}.wfm"
    p.write_bytes(build_tek_wfm003(v, srate=srate, endian=endian, data_type=data_type, unit="V", label="CH2"))
    assert detect_import_format(p) == "tek-wfm"

    imp = import_capture(p)
    assert imp.format == "tek-wfm"
    assert imp.settings["Vendor"] == "Tektronix"
    assert set(imp.capture.traces) == {2}
    assert imp.capture.ch2.srate == pytest.approx(srate, rel=1e-6)
    assert imp.capture.ch2.trigger_index == 1000
    assert np.allclose(imp.capture.ch2.volts, v, atol=1e-3)

    # WFM#002 must be rejected cleanly instead of misread with WFM#003 offsets
    p_old = tmp_path / "legacy_002.wfm"
    p_old.write_bytes(build_tek_wfm003(v, srate=srate, version=b":WFM#002"))
    with pytest.raises(ImportFormatError, match="only :WFM#003 is supported"):
        import_capture(p_old)

    # num_bytes_per_point mismatch rejected
    bad_bpp = bytearray(build_tek_wfm003(v, srate=srate, data_type=0))
    bad_bpp[15] = 4  # claims 4 bytes/pt while data_type=0 (int16) is 2 bytes/pt
    p_bpp = tmp_path / "bad_bpp.wfm"
    p_bpp.write_bytes(bytes(bad_bpp))
    with pytest.raises(ImportFormatError, match="num_bytes_per_point"):
        import_capture(p_bpp)

    # M-1: non-zero precharge/postcharge & tfrac must NOT shift trigger_index away from -dim_offset / dim_scale
    p_pre = tmp_path / f"tek_precharge_{data_type}.wfm"
    p_pre.write_bytes(
        build_tek_wfm003(
            v,
            srate=srate,
            endian=endian,
            data_type=data_type,
            label="CHAN3",
            precharge_points=16,
            postcharge_points=8,
            tfrac=0.35,
        )
    )
    imp_pre = import_capture(p_pre)
    assert set(imp_pre.capture.traces) == {3}
    assert len(imp_pre.capture.ch3.volts) == len(v)
    assert imp_pre.capture.ch3.trigger_index == 1000  # NOT 984!
    assert imp_pre.settings["Trigger fraction"] == "0.35"
    assert np.allclose(imp_pre.capture.ch3.volts, v, atol=1e-3)

    # L-3: non-finite Tektronix output (overflowing vertical scale) rejected
    bad_inf = bytearray(build_tek_wfm003(np.full(64, 10.0), srate=srate, endian=endian, data_type=4))
    struct.pack_into(f"{endian}d", bad_inf, 168, 1e308)
    p_inf = tmp_path / f"tek_inf_{data_type}.wfm"
    p_inf.write_bytes(bytes(bad_inf))
    with pytest.raises(ImportFormatError, match="non-finite"):
        import_capture(p_inf)


def test_import_siglent_wavedesc_and_v124_explicit_rejection(tmp_path):
    """C2 & L8: raw WAVEDESC preserves channel (wave_source @ 344) & probe; unverified USB .bin v1/v2/v4 rejected."""
    srate = 400_000.0
    v2 = _sine(2000, freq=1000.0, srate=srate, amp=1.0)
    # Pre-probe 0.1 V/div * 10x probe = 1.0 V/div displayed
    desc = WaveDesc(1, 1, len(v2), 0, 1, 0.1, 0.0, 7680.0, 12, 1.0 / srate, 0.0, 10.0)
    wd = bytearray(pack_wavedesc(desc))
    struct.pack_into("<H", wd, 344, 1)  # wave_source = 1 -> CH2
    codes = np.round(v2 * (7680.0 / 1.0)).astype("<i2").tobytes()
    p_wd = tmp_path / "sig_wavedesc.bin"
    p_wd.write_bytes(bytes(wd) + codes)

    assert detect_import_format(p_wd) == "siglent-bin"
    imp_wd = import_capture(p_wd)
    assert set(imp_wd.capture.traces) == {2}
    assert imp_wd.capture.ch2.vdiv == pytest.approx(1.0)
    assert np.allclose(imp_wd.capture.ch2.volts, v2, atol=1e-3)

    # L-4: Siglent WAVEDESC with sparsing > 1 where wave_array_count stores the full record count
    desc_sp = WaveDesc(1, 1, 2000, 0, 4, 0.1, 0.0, 7680.0, 12, 1.0 / srate, 0.0, 10.0)
    wd_sp = bytearray(pack_wavedesc(desc_sp))
    struct.pack_into("<H", wd_sp, 344, 2)  # CH3
    thinned_v = v2[::4]
    codes_sp = np.round(thinned_v * (7680.0 / 1.0)).astype("<i2").tobytes()
    p_sp = tmp_path / "sig_sparse.bin"
    p_sp.write_bytes(bytes(wd_sp) + codes_sp)
    imp_sp = import_capture(p_sp)
    assert set(imp_sp.capture.traces) == {3}
    assert len(imp_sp.capture.ch3.volts) == 500
    assert imp_sp.capture.ch3.srate == pytest.approx(srate / 4.0)

    # Siglent USB .bin v4 container rejected cleanly instead of misparsed
    p_v4 = tmp_path / "sig_v4.bin"
    p_v4.write_bytes(struct.pack("<I", 4) + b"\x00" * 4096)
    with pytest.raises(ImportFormatError, match="v4.0.*not yet supported"):
        import_capture(p_v4)


def test_import_errors_on_corrupt_or_unknown_files(tmp_path):
    bad_wfm = tmp_path / "junk.wfm"
    bad_wfm.write_bytes(b"NOT_A_WFM_FILE")
    with pytest.raises(ImportFormatError):
        import_capture(bad_wfm)

    bad_ext = tmp_path / "mystery.xyz"
    bad_ext.write_bytes(b"12345")
    with pytest.raises(ImportFormatError):
        import_capture(bad_ext)

    empty_csv = tmp_path / "empty.csv"
    empty_csv.write_text("", encoding="utf-8")
    with pytest.raises(ImportFormatError):
        import_capture(empty_csv)

    # Truncated WAVEDESC wraps ProtocolError cleanly into ImportFormatError (H3)
    trunc_wd = tmp_path / "trunc.bin"
    trunc_wd.write_bytes(b"WAVEDESC" + b"\x00" * 350)
    with pytest.raises(ImportFormatError):
        import_capture(trunc_wd)
