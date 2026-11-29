import numpy as np
import pytest
from click.testing import CliRunner

from hantek_dso2000 import Scope
from hantek_dso2000.arb import ARB_POINTS, arb_block, arb_codes
from hantek_dso2000.cli import main
from hantek_dso2000.fake import FakeTransport


@pytest.fixture(autouse=True)
def _no_settle(monkeypatch):
    monkeypatch.setattr("hantek_dso2000.scope.ARB_SETTLE_S", 0)


def test_codes_map_minus_one_to_zero_and_plus_one_to_4095():
    x = np.linspace(-1, 1, ARB_POINTS)
    codes = arb_codes(x)
    assert codes.dtype == np.uint16 and len(codes) == 4096
    assert codes[0] == 0 and codes[-1] == 4095
    assert codes[2047] == round((x[2047] + 1) / 2 * 4095)


def test_any_length_is_resampled_periodically_to_4096():
    codes = arb_codes([-1.0, 1.0])          # half low, half high, interpolated around the period
    assert len(codes) == 4096
    assert codes[0] == 0 and codes[2048] == 4095
    assert codes[1024] == round(0.5 * 4095) and codes[3072] == round(0.5 * 4095)


@pytest.mark.parametrize("bad", [[0.0], [0.0, 1.5], [0.0, -1.01], [0.0, float("nan")], [[0.0, 1.0]]])
def test_bad_samples_are_rejected(bad):
    with pytest.raises(ValueError):
        arb_codes(bad)


def test_block_is_exactly_4096_little_endian_points():
    codes = np.arange(4096, dtype=np.uint16)
    b = arb_block(codes)
    assert b.startswith(b":DDS:ARB:DAC16:BIN #48192")
    payload = b[len(b":DDS:ARB:DAC16:BIN #48192"):]
    assert len(payload) == 8192
    assert np.array_equal(np.frombuffer(payload, "<u2"), codes)


@pytest.mark.parametrize("codes", [np.zeros(4095, np.uint16), np.zeros(4097, np.uint16),
                                   np.full(4096, 4096, np.uint16)])
def test_block_refuses_anything_that_could_hang_the_scope(codes):
    with pytest.raises(ValueError):
        arb_block(codes)


def test_fake_hangs_on_a_wrong_length_upload_like_the_real_scope():
    t = FakeTransport()
    t.write_raw(b":DDS:ARB:DAC16:BIN #41000" + bytes(1000))
    assert t.hang


def test_upload_writes_into_the_chosen_slot_and_selects_it():
    s = Scope.open(fake=True)
    x = np.sin(np.linspace(0, 2 * np.pi, 100, endpoint=False))
    s.gen.upload_arb(3, x)
    assert np.array_equal(s.transport.arb[3], arb_codes(x))
    assert 1 not in s.transport.arb
    assert s.gen.shape == "arb3"


@pytest.mark.parametrize("slot", [0, 5, "2"])
def test_upload_rejects_bad_slot_without_touching_the_scope(slot):
    s = Scope.open(fake=True)
    before = dict(s.transport.state)
    with pytest.raises(ValueError):
        s.gen.upload_arb(slot, [0.0, 1.0])
    assert s.transport.state == before and s.transport.arb == {}


def test_upload_inside_preserved_restores_the_shape_but_not_the_table():
    s = Scope.open(fake=True)
    shape = s.gen.shape
    with s.preserved():
        s.gen.upload_arb(1, [-1.0, 1.0])
    assert s.gen.shape == shape
    assert 1 in s.transport.arb


def test_cli_arb_uploads_a_csv(tmp_path):
    f = tmp_path / "wave.csv"
    f.write_text("-1\n0\n1\n0\n", encoding="utf-8")
    r = CliRunner().invoke(main, ["--fake", "arb", "2", str(f)])
    assert r.exit_code == 0, r.output
    assert "ARB2" in r.output and "4 samples" in r.output


def test_cli_arb_rejects_out_of_range_file(tmp_path):
    f = tmp_path / "wave.csv"
    f.write_text("0,2\n", encoding="utf-8")
    r = CliRunner().invoke(main, ["--fake", "arb", "1", str(f)])
    assert r.exit_code == 2
    assert "-1..1" in r.output
