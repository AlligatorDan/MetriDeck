import pytest

from .looks import closes


def test_demo_launcher_does_not_reuse_an_existing_service(tmp_path, monkeypatch, make_service):
    import os
    from pathlib import Path

    from metrideck.desk import demo, launch
    from metrideck.service.client import RemoteTransport
    from metrideck.service.launch import find_service

    root = tmp_path / "demo"
    unrelated, endpoint = make_service(lambda resource, timeout: pytest.fail("unrelated service received USB work"),
                                       endpoint_dir=root / "service")
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(root / "service"))
    monkeypatch.setattr(demo, "demo_root", lambda: root)
    demo_dirs = []

    def show_window(config, *, is_demo):
        assert is_demo
        assert config.captures_dir == root / "captures"
        directory = Path(os.environ["METRIDECK_SERVICE_DIR"])
        demo_dirs.append(directory)
        assert directory != root / "service"
        ep = find_service(directory)
        assert ep is not None and ep != endpoint
        remote = RemoteTransport.connect(ep, name="demo test")
        try:
            assert "FAKE" in remote.query("*IDN?")
        finally:
            remote.close()
        return 0

    monkeypatch.setattr(launch, "_show_window", show_window)
    assert launch.main(["metrideck", "--demo"]) == 0
    assert os.environ["METRIDECK_SERVICE_DIR"] == str(root / "service")
    assert find_service(root / "service") == endpoint
    assert not demo_dirs[0].exists()


@pytest.fixture
def demo_config(tmp_path, monkeypatch):
    from metrideck.desk import demo

    monkeypatch.setattr(demo, "demo_root", lambda: tmp_path / "demo")
    with demo.session() as cfg:
        yield cfg


def test_demo_capture_glitch_and_report(demo_config, request):
    pytest.importorskip("PySide6")
    pytest.importorskip("pytestqt")
    openpyxl = pytest.importorskip("openpyxl")
    from PySide6.QtWidgets import QPushButton

    from metrideck.desk import demo
    from metrideck.desk.window import MainWindow

    qtbot = request.getfixturevalue("qtbot")
    win = MainWindow(demo_config)
    qtbot.addWidget(win, before_close_func=lambda win: closes(qtbot, win))
    demo.install_controls(win)
    win.show()
    assert win.library_tab.folders_button.isHidden()

    qtbot.waitUntil(lambda: win.capture_tab.capture_button.isEnabled(), timeout=10000)
    with qtbot.waitSignal(win.capture_tab.capture_saved, timeout=10000):
        win.capture_tab.capture_button.click()

    sample_button = next(button for button in win.findChildren(QPushButton)
                         if button.text() == "Open glitch sample")
    sample_button.click()
    analyse = win.analyse_tab
    assert win.tabs.currentWidget() is analyse
    # a library listing still in flight repopulates the picker, which discards a run started before it lands
    assert win.lister.wait(30_000), "the library listing did not finish"
    qtbot.waitUntil(lambda: analyse.run_button.isEnabled(), timeout=30000)
    analyse.select_tool("events")
    analyse.kind_combo.setCurrentText("pulses")
    analyse.fields["pulses"]["width_lt"].setText("20u")
    with qtbot.waitSignal(analyse.analysed, timeout=30000):     # a full-suite run loads the machine
        analyse.run_button.click()
    events = analyse.last_result.events
    assert len(events) == 1
    assert events[0].width == pytest.approx(10e-6)

    report = win.report_tab
    win.tabs.setCurrentWidget(report)
    qtbot.waitUntil(lambda: report.export_button.isEnabled())
    report.export_button.click()
    qtbot.waitUntil(lambda: report._folder is not None and not report._tasks, timeout=10000)
    workbook = openpyxl.load_workbook(report._xlsx, read_only=True)
    try:
        values = {cell for row in workbook["Summary"].values for cell in row}
        assert "Demo glitch" in values
        assert any(isinstance(value, str) and "pulse" in value.lower() for value in values)
    finally:
        workbook.close()
