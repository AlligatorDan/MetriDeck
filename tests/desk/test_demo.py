from pathlib import Path

import numpy as np

from freescope.desk import demo
from freescope.desk.library import Library


def test_demo_isolation_and_sample(tmp_path, monkeypatch):
    monkeypatch.setenv("FREESCOPE_SERVICE_DIR", str(tmp_path / "real-service"))
    monkeypatch.setenv("FREESCOPE_SERVICE_EXTRA_ARGS", "--real")
    cfg = demo.configure(tmp_path / "demo")
    assert cfg.captures_dir == tmp_path / "demo" / "captures"
    assert cfg.reports_dir == tmp_path / "demo" / "reports"
    assert cfg.path == tmp_path / "demo" / "desk.json"
    import os
    assert os.environ["FREESCOPE_SERVICE_DIR"] == str(tmp_path / "demo" / "service")
    assert "--fake" in os.environ["FREESCOPE_SERVICE_EXTRA_ARGS"]
    lib = Library(cfg.captures_dir)
    first = demo.sample(lib)
    second = demo.sample(lib)
    assert first.npz != second.npz
    trace = first.load_capture().ch1
    assert np.count_nonzero(trace.volts) == 10
    assert trace.volts.max() == 2
