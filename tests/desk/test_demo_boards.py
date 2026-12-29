"""The two I/O boards of the demo, used through the real tab, and its script, which switches one of them beside the supply."""
from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from metrideck import open_instrument  # noqa: E402
from metrideck.auxio.files import take_in  # noqa: E402
from metrideck.auxio.profile import io_profile_from_text  # noqa: E402
from metrideck.desk import demo, demo_boards, demo_script  # noqa: E402
from metrideck.desk.demo_boards import SimulatedBoards  # noqa: E402
from metrideck.drivers.loader import REGISTRY  # noqa: E402
from metrideck.instruments import registry  # noqa: E402
from metrideck.instruments.registry import InstrumentConfig  # noqa: E402
from metrideck.outputs.sim import SimInstrument  # noqa: E402
from metrideck.service import bare_port, launch  # noqa: E402
from metrideck.service.bare_port import PortSettings  # noqa: E402

from .looks import buttons, press, says  # noqa: E402
from .test_demo_script import (  # noqa: E402,F401
    SUPPLY,
    is_on,
    owner,
    run_script,
    runs_with_ch1_on,
    script_button,
    window,
)
from .test_io_page import connected  # noqa: E402,F401

FIXTURE, RELAYS = demo.SIMULATED_FIXTURE.id, demo.SIMULATED_RELAYS.id


def board(ident: str = FIXTURE) -> dict:
    """As the service says it is: the values of its outputs."""
    status = launch.fetch_status(launch.find_service(), protocol=2) or {}
    return {o["channel"]: o["value"] for o in status["instruments"][ident]["io"]["outputs"]}


@pytest.fixture
def tab(window, connected):  # noqa: F811
    window.tabs.setCurrentWidget(window.io_page)
    connected(window.io_page)
    return window.io_page


@pytest.fixture
def commands(monkeypatch):
    """What the supply and the boards of the demo are sent, in one row."""
    sent: list[str] = []
    supply_connects, board_connects = SimInstrument.connect, SimulatedBoards.connect

    def connect_supply(self):
        self.hook = lambda cmd, _conn: sent.append(cmd)
        return supply_connects(self)

    def connect_board(self, config):
        stream = board_connects(self, config)
        stream.board.before = lambda _n, line: sent.append(line)
        return stream
    monkeypatch.setattr(SimInstrument, "connect", connect_supply)
    monkeypatch.setattr(SimulatedBoards, "connect", connect_board)
    return sent


# ---- the boards ----------------------------------------------------------------------------------------------------
def test_the_demo_has_a_board_that_talks_text_and_one_that_talks_modbus(owner):  # noqa: F811
    with demo.session():
        assert demo.DEMO_INSTRUMENTS[-2:] == (InstrumentConfig("fixture", "demo-fixture", "COM12"),
                                              InstrumentConfig("relays", "demo-relays", "COM13"))
        profiles = [REGISTRY.get(c.model).io for c in demo.DEMO_INSTRUMENTS[-2:]]
        assert [p.connection for p in profiles] == ["serial", "modbus-rtu"]
        assert {Path(p.source).parent for p in profiles} == {demo.demo_root() / "profiles"}
        assert set(board()) >= {"dut_power", "fan"}


def test_both_work_through_the_tab(tab, connected, qtbot):  # noqa: F811
    assert [text.partition(" · ")[2] for text in buttons(tab.strip)[:2]] == ["COM12", "COM13"]
    fixture = tab.panels[FIXTURE]
    assert fixture.inputs["lid"].reading.text() == "closed"
    assert 15 < float(fixture.inputs["t_board"].reading.text().split()[0]) < 40, "a board at a bench"
    press(fixture.outputs["dut_power"], "on")
    qtbot.waitUntil(lambda: fixture.outputs["dut_power"].reading.text() == "on", timeout=5000)
    fixture.commands["move"].fields["steps"].setText("200")
    press(fixture.commands["move"], "Run")
    qtbot.waitUntil(lambda: fixture.commands["move"].answer.text().startswith("done at "), timeout=5000)
    press(fixture, "All safe")
    qtbot.waitUntil(lambda: fixture.outputs["dut_power"].reading.text() == "off", timeout=5000)
    tab.select(RELAYS)
    relays = connected(tab, RELAYS)
    relays.outputs["heater"].field.setText("40")
    press(relays.outputs["heater"], "Set")
    qtbot.waitUntil(lambda: relays.outputs["heater"].reading.text() == "40 %", timeout=5000)
    press(relays, "All safe")
    qtbot.waitUntil(lambda: relays.outputs["heater"].reading.text() == "0 %", timeout=5000)


def test_a_check_finds_nothing_wrong_with_them(tab, qtbot):
    fixture = tab.panels[FIXTURE]
    press(fixture, "Check board…")
    check = fixture.check_window
    check.ticks["dut_power"].setChecked(True)
    press(check, "Start")
    qtbot.waitUntil(lambda: "Passed: it went safe by itself." in says(check), timeout=20000)
    assert board()["dut_power"] == "off"


def test_a_changed_file_is_followed_by_the_simulated_board(tab, qtbot):
    file = Path(tab.panels[FIXTURE].profile.source)
    file.write_text(file.read_text("utf-8").replace("lid", "cover").replace("LID=", "COVER="), "utf-8")
    qtbot.waitUntil(lambda: "Use the new file" in buttons(tab.panels[FIXTURE]), timeout=5000)
    press(tab.panels[FIXTURE], "Use the new file")
    qtbot.waitUntil(lambda: "cover" in tab.panels[FIXTURE].inputs, timeout=5000)
    qtbot.waitUntil(lambda: tab.panels[FIXTURE].inputs["cover"].reading.text() == "closed", timeout=5000)


def test_each_start_has_the_boards_as_they_were_delivered(owner):  # noqa: F811
    with demo.session():
        file = Path(REGISTRY.get("demo-fixture").io.source)
        as_delivered = file.read_text("utf-8")
        file.write_text("nonsense: [", "utf-8")
    with demo.session():
        assert file.read_text("utf-8") == as_delivered and set(board()) >= {"dut_power"}


def test_one_that_is_added_in_the_demo_is_simulated_too(tab, window, connected, tmp_path, qtbot):  # noqa: F811
    file = tmp_path / "mine.yaml"
    file.write_text(Path(tab.panels[FIXTURE].profile.source).read_text("utf-8").replace("demo-fixture", "my-board"), "utf-8")
    take_in(file)
    registry.add_instrument("my-board", id="mine", port="COM14")
    window.instruments_page._on_instruments_changed("")
    launch_reload()
    tab.select("mine")
    connected(tab, "mine")


def test_terminal_only_talks_to_the_simulated_board_and_no_real_port_is_opened(tab, connected, monkeypatch, qtbot):  # noqa: F811
    opened = []
    monkeypatch.setattr(bare_port, "open_stream", lambda _profile, endpoint: opened.append(endpoint))
    tab.panels[FIXTURE].terminal_only.emit()
    press(tab.port_window, "Open")
    qtbot.waitUntil(lambda: tab.state() == ("green", "open"), timeout=5000)
    terminal = tab.terminals[tab.current()]
    terminal.terminal.line.emit("K1 1")
    qtbot.waitUntil(lambda: "OK" in terminal.terminal.text(), timeout=5000)
    press(terminal, "Close")
    connected(tab)
    qtbot.waitUntil(lambda: board()["dut_power"] == "off", timeout=5000)
    press(tab.strip, "Open a port…")
    tab.port_window.show_settings(PortSettings("text", "COM77"))
    press(tab.port_window, "Open")
    qtbot.waitUntil(lambda: "COM77 was not opened: the instruments here are simulated" in says(tab.port_window), timeout=5000)
    assert opened == []


def launch_reload() -> None:
    from metrideck.service.client import RemoteTransport

    connection = RemoteTransport.connect(launch.find_service(), kind="client", share=True, protocol=2, name="test")
    try:
        connection.reload_instruments()
    finally:
        connection.close()


def test_a_board_stays_as_it_is_while_nobody_is_connected_to_it(owner):  # noqa: F811
    with demo.session():
        boards = SimulatedBoards()
        first = boards.connect(demo.SIMULATED_RELAYS)
        first.board.change("dut_power", "on")
        first.close()
        assert boards.connect(demo.SIMULATED_RELAYS).board.outputs["dut_power"] == "on"


def test_their_files_can_be_read_as_examples():
    for text in demo_boards.FILES.values():
        assert text.startswith("#") and "safe:" in text


# ---- the script ------------------------------------------------------------------------------------------------------
def test_the_script_switches_the_relay_too_and_the_supply_off_first(owner, commands):  # noqa: F811
    with demo.session():
        done = run_script("--seconds", "1.5")
        assert done.returncode == 0, done.stderr
        assert "dut_power is on" in done.stdout.splitlines()[0]
        assert board()["dut_power"] == "off" and not is_on(SUPPLY, "CH1")
    assert commands.index("K1 1") < commands.index("OUTPut CH1,ON")
    assert commands.index("OUTPut CH1,OFF", commands.index("OUTPut CH1,ON")) < commands.index("K1 0", commands.index("K1 1"))


def test_the_relay_goes_off_too_if_somebody_switches_ch1_off(owner, qtbot, capsys):  # noqa: F811
    said = []

    def has_said(what: str) -> bool:
        said.append(capsys.readouterr().out)
        return what in "".join(said)

    with demo.session():
        script = threading.Thread(target=demo_script._use_them, args=(30.0,))
        script.start()
        # (not as soon as CH1 is on: a Safe State before the script has been told so ends its call with `Interrupted`)
        qtbot.waitUntil(lambda: has_said("CH1 at 5 V"), timeout=10000)
        with open_instrument(demo.SIMULATED_SUPPLY) as psu:
            psu.safe_state()
        script.join(10)
        assert not script.is_alive() and has_said("CH1 is off") and board()["dut_power"] == "off"


def test_stopping_it_from_the_tab_switches_the_supply_off_first(commands, tab, window, qtbot):  # noqa: F811
    runs_with_ch1_on(qtbot, window)
    qtbot.waitUntil(lambda: tab.panels[FIXTURE].outputs["dut_power"].reading.text() == "on", timeout=10000)
    qtbot.waitUntil(lambda: "demo_script.py" in tab.panels[FIXTURE].state()[1], timeout=10000)
    press(tab.panels[FIXTURE].outputs["dut_power"], "off")
    qtbot.waitUntil(lambda: window.busy.popup_of(FIXTURE) is not None, timeout=5000)
    popup = window.busy.popup_of(FIXTURE)
    assert "demo_script.py is using fixture" in says(popup) and "It also controls the supply spd3303x." in says(popup)
    commands.clear()
    press(popup, "Stop the script")
    qtbot.waitUntil(lambda: "demo_script.py is stopped" in says(popup), timeout=20000)
    assert "spd3303x CH1: is off" in says(popup) and "fixture dut_power: is at its safe value" in says(popup)
    assert commands.index("OUTPut CH1,OFF") < commands.index("K1 0")
    qtbot.waitUntil(lambda: script_button(window).text() == "Demo script", timeout=20000)


def test_it_switches_nothing_if_only_the_supply_is_the_demos(owner):  # noqa: F811
    with demo.session():
        registry.remove_instrument(FIXTURE)
        launch_reload()
        done = run_script("--seconds", "1")
        assert done.returncode != 0 and "only for the demo" in done.stderr and not is_on(SUPPLY, "CH1")


def test_the_script_knows_both_by_their_names():
    assert (demo_script.SUPPLY, demo_script.FIXTURE) == (demo.SIMULATED_SUPPLY, demo.SIMULATED_FIXTURE)


def test_the_files_describe_what_their_names_say():
    models = {config.model for config in (demo.SIMULATED_FIXTURE, demo.SIMULATED_RELAYS)}
    assert {io_profile_from_text(text, source=name).id for name, text in demo_boards.FILES.items()} == models
