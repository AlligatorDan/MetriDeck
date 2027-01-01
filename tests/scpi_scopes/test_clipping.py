"""A signal beyond the range of the samples of a Siglent, Rigol or Hantek 2C/2D scope is clipped, and says so."""
from __future__ import annotations

import pytest

from metrideck.instruments.scpi_scopes.hantek_2xx2 import FakeHantek2xx2, Hantek2xx2
from metrideck.instruments.scpi_scopes.rigol_dho import RigolDHO
from metrideck.importers.siglent_bin import import_siglent_bin
from metrideck.instruments.scpi_scopes.siglent_hd import SiglentHD, WaveDesc, pack_wavedesc
from metrideck.scope import _CLIPPED, sample_item
from metrideck.storage.capture_store import has_hdf5, has_parquet, load_capture_data, save_capture_data

SCOPES = [SiglentHD, RigolDHO, Hantek2xx2]


@pytest.fixture(params=SCOPES, ids=lambda cls: cls.__name__)
def scope(request):
    return request.param.open(fake=True)


def test_a_signal_beyond_the_range_is_clipped_and_has_no_voltages(scope):
    scope.set_channel(1, vdiv=0.1)                  # the simulated CH1 is a 2 Vpp sine
    trace = scope.capture(channels=[1]).ch1
    assert trace.clipped
    assert trace.window(0.0, before=1e-3, after=1e-3).clipped
    assert scope.measure(1, "vpp") is None and scope.measure(1, "vmax") is None
    assert scope.measure(1)["rms"] is None
    assert sample_item(trace, "vpp") == (None, _CLIPPED)                  # what a test plan takes its value from
    assert scope.measure(1, "freq") == pytest.approx(1000, rel=0.02)


def test_a_signal_inside_the_range_is_not_clipped(scope):
    trace = scope.capture(channels=[1]).ch1         # 1 V/div
    assert not trace.clipped
    assert scope.measure(1, "vpp") == pytest.approx(2.0, abs=0.1)


@pytest.mark.parametrize("suffix", [".npz", ".parquet", ".h5"])
def test_a_saved_capture_still_knows_that_it_was_clipped(scope, tmp_path, suffix):
    if suffix == ".parquet" and not has_parquet() or suffix == ".h5" and not has_hdf5():
        pytest.skip("optional backend is not installed")
    scope.set_channel(1, vdiv=0.1)
    path = tmp_path / f"clipped{suffix}"
    save_capture_data(scope.capture(channels=[1]), path)
    assert load_capture_data(path).ch1.clipped
    assert load_capture_data(path, start=0, stop=2000).ch1.clipped


def test_an_imported_siglent_file_says_that_it_was_clipped(tmp_path):
    path = tmp_path / "clipped.bin"
    desc = WaveDesc(0, 0, 3, 0, 1, 1.0, 0.0, 30.0, 8, 1e-6, 0.0, 1.0)          # comm_type 0: one byte a sample
    path.write_bytes(pack_wavedesc(desc) + bytes([0, 127, 0]))
    assert import_siglent_bin(path).capture.ch1.clipped
    path.write_bytes(pack_wavedesc(desc) + bytes([0, 126, 0]))
    assert not import_siglent_bin(path).capture.ch1.clipped
