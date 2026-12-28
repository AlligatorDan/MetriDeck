from pathlib import Path

import numpy as np

from metrideck.desk import demo
from metrideck.desk.library import Library
from metrideck.instruments.registry import load_instruments

from .looks import closes


def test_demo_isolation_and_sample(tmp_path, monkeypatch):
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path / "real-service"))
    monkeypatch.setenv("METRIDECK_SERVICE_EXTRA_ARGS", "--real")
    cfg = demo.configure(tmp_path / "demo")
    assert cfg.captures_dir == tmp_path / "demo" / "captures"
    assert cfg.reports_dir == tmp_path / "demo" / "reports"
    assert cfg.logs_dir == tmp_path / "demo" / "logs"
    assert cfg.path == tmp_path / "demo" / "desk.json"
    import os
    assert os.environ["METRIDECK_SERVICE_DIR"] == str(tmp_path / "demo" / "service")
    assert "--fake" in os.environ["METRIDECK_SERVICE_EXTRA_ARGS"]
    lib = Library(cfg.captures_dir)
    first = demo.sample(lib)
    second = demo.sample(lib)
    assert first.npz != second.npz
    trace = first.load_capture().ch1
    assert np.count_nonzero(trace.volts) == 10
    assert trace.volts.max() == 2


def test_demo_root_uses_env_or_platformdirs(tmp_path, monkeypatch):
    monkeypatch.setenv("METRIDECK_DEMO_DIR", str(tmp_path / "custom-demo"))
    assert demo.demo_root() == tmp_path / "custom-demo"
    monkeypatch.delenv("METRIDECK_DEMO_DIR")
    calls = []
    monkeypatch.setattr(demo.platformdirs, "user_data_path",
                        lambda *a, **kw: calls.append((a, kw)) or (tmp_path / "data" / "MetriDeck Demo"))
    assert demo.demo_root() == tmp_path / "data" / "MetriDeck Demo"
    assert calls == [(("MetriDeck Demo",), {"appauthor": False})]


def test_demo_has_its_own_instrument_list(tmp_path, monkeypatch):
    """The demo never reads or writes the owner's meters: its registry lives in its own folder and already
    holds the simulated meter its service serves."""
    monkeypatch.setattr(demo, "demo_root", lambda: tmp_path / "demo")
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "owner" / "instruments.json"))
    (tmp_path / "owner").mkdir()
    (tmp_path / "owner" / "instruments.json").write_text("{}", encoding="utf-8")
    with demo.session():
        assert load_instruments() == [demo.HANTEK_ENTRY, *demo.DEMO_INSTRUMENTS]
        assert Path(demo.registry_path()) == tmp_path / "demo" / "instruments.json"
    assert load_instruments() == [demo.HANTEK_ENTRY]
    assert (tmp_path / "owner" / "instruments.json").read_text(encoding="utf-8") == "{}"


def test_demo_logs_redirected(tmp_path, monkeypatch, qtbot):
    """A log written while the demo runs lands in the demo's own logs folder: the demo writes its desk
    config down, so a `DeskConfig.load()` in this process - the one a window does on its own - takes the
    demo's folders, and a child process started from the demo inherits the same environment and reads the
    same file. (A command started in a terminal of its own has its own environment: that one is not
    redirected, and the demo does not claim it is.)"""
    from PySide6.QtCore import Qt

    import os

    from metrideck.desk.config import DeskConfig
    from metrideck.desk.window import MainWindow
    from .test_fluke_panel import StubFlukeWorker
    from .test_library_tab import write_log
    from .test_window import StubWorker

    monkeypatch.setattr(demo, "demo_root", lambda: tmp_path / "demo")
    with demo.session() as cfg:
        assert cfg.logs_dir == tmp_path / "demo" / "logs"
        assert DeskConfig.load().logs_dir == cfg.logs_dir   # what this process reads, window or CLI
        assert os.environ["METRIDECK_DESK_CONFIG"] == str(tmp_path / "demo" / "desk.json")  # ... and a child's
        write_log(cfg.logs_dir, "Demo log", 2)
        win = MainWindow(cfg, StubWorker(), make_fluke_worker=StubFlukeWorker)
        qtbot.addWidget(win)
        try:
            table = win.library_tab.logs_table
            assert [table.item(r, 1).text() for r in range(table.rowCount())] == ["Demo log"]
            assert table.item(0, 0).data(Qt.UserRole).startswith(str(tmp_path / "demo" / "logs"))
        finally:
            closes(qtbot, win)
    assert (tmp_path / "demo" / "logs").is_dir()


def test_demo_captures_the_simulated_meter(tmp_path, monkeypatch, qtbot):
    """`metrideck --demo` can be walked through with a meter: select it, capture it, it lands in the Library."""
    from metrideck.desk.window import MainWindow

    monkeypatch.setattr(demo, "demo_root", lambda: tmp_path / "demo")
    with demo.session() as cfg:
        win = MainWindow(cfg)
        qtbot.addWidget(win)
        try:
            win.show()
            qtbot.waitUntil(lambda: win.desk_status.color() == "green", timeout=10000)
            meter_id = demo.SIMULATED_METER.id
            assert meter_id in win.meters_page.panels
            assert demo.SIMULATED_199C.id in win.meters_page.panels
            assert demo.SIMULATED_LCR.id in win.meters_page.panels
            assert meter_id not in win.instruments_page.panels
            win.tabs.setCurrentWidget(win.meters_page)
            win.meters_page.select(meter_id)
            assert meter_id in win.desk_status.text() or win.desk_status.text() == "Free"
            panel = win.meters_page.panels[meter_id]
            panel.capture_ab_button.click()
            # the file can be written before the panel hears its save finished: closing in between asks
            # "close during a capture?", which the test's dialog guard reports as a failure
            qtbot.waitUntil(lambda: bool(win.library.list_captures()) and not panel.capture_in_progress(),
                            timeout=30000)
            records = win.library.list_captures()
            assert len(records) == 1
            assert records[0].client == "Fluke 123"
            assert records[0].settings["Channel 1 label"] == "A"
        finally:
            closes(qtbot, win)


def test_demo_holds_service_lock_against_stray_service(tmp_path, monkeypatch):
    """While --demo serves its simulated bench, `service.lock` keeps a stray real service from starting
    in its folder and overwriting the simulated endpoint."""
    import os
    from pathlib import Path

    from metrideck.service import app as service_app
    from metrideck.service.endpoint import read_endpoint, try_lock_file, unlock_file

    monkeypatch.setattr(demo, "demo_root", lambda: tmp_path / "demo")
    with demo.session():
        directory = Path(os.environ["METRIDECK_SERVICE_DIR"])
        before = read_endpoint(directory)
        assert before is not None
        with open(directory / "service.lock", "a+b") as probe:
            got = try_lock_file(probe)
            if got:
                unlock_file(probe)
            assert not got, "demo.session() must hold service.lock"
        # A racing service launch into the demo dir sees the lock and exits without touching the endpoint.
        assert service_app.main(["--no-tray"]) == 0
        assert read_endpoint(directory) == before
