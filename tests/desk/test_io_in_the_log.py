"""The channels of I/O boards in the Log tab. Against a real service with simulated boards."""
from __future__ import annotations

import json
import time

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, QRect  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from metrideck.auxio.profile import load_io_profile  # noqa: E402
from metrideck.datalog import LogDefinition, ReadingRef, TriggerRule  # noqa: E402
from metrideck.desk import colours  # noqa: E402
from metrideck.desk.log_worker import LogWorker  # noqa: E402
from metrideck.drivers.loader import REGISTRY  # noqa: E402
from metrideck.instruments.registry import InstrumentConfig  # noqa: E402

from auxio.rig import MODBUS  # noqa: E402
from service.conftest import OTHER_PID, as_process, board_text, io, make_io, wait_until  # noqa: E402,F401  (fixtures)

from .looks import buttons, fonts, press  # noqa: E402,F401  (fixture)
from .test_io_page import connected, make_window, status_of, two  # noqa: E402,F401  (fixtures)
from .test_log_tab import load_preset, preset_tab  # noqa: E402

HINT = "fixture: its values can be 1 s old (poll_s in its file), so faster rows may repeat the last one."


def definition(readings: str, rows: int = 3, *triggers: str) -> LogDefinition:
    return LogDefinition("Lid", tuple(map(ReadingRef.parse, readings.split())), 0.2, max_rows=rows,
                         triggers=tuple(map(TriggerRule.parse, triggers)))


# ---- the log itself ------------------------------------------------------------------------------------------------------
@pytest.fixture
def worker(qtbot):
    made = LogWorker().start()
    yield made
    assert made.shutdown(10)


def logged(qtbot, worker, tmp_path, what: LogDefinition) -> tuple[str, list[str]]:
    """How it ended, and the lines of its file."""
    with qtbot.waitSignal(worker.finished, timeout=15000) as ended:
        worker.start_log(what, tmp_path / "logs")
    return ended.args[0], [] if worker.csv_path is None else worker.csv_path.read_text("utf-8").splitlines()


def test_a_board_is_logged(qtbot, worker, io, tmp_path):  # noqa: F811
    io.board.set_input("lid", "open")
    keeps = io.client("keeps it connected")
    wait_until(lambda: keeps.view().inputs[1].value == "open", timeout=5)
    reason, (header, *rows) = logged(qtbot, worker, tmp_path, definition("fixture:lid fixture:fan", 3, "fixture:lid is open:bookmark"))
    assert reason == "rows" and header == "time,elapsed_s,fixture.lid [closed=0 open=1],fixture.fan [%]"
    assert [row.split(",")[2:] for row in rows] == [["1.0", "100.0"]] * 3
    assert [n for n in worker.take().notices if "bookmark" in n] == ["bookmark row 0 fixture:lid: fixture:lid is open (value=1)"]
    wait_until(lambda: [c["name"] for c in status_of(io)["clients"]] == ["keeps it connected"])


def test_the_service_sees_who_that_is(qtbot, worker, io, tmp_path):  # noqa: F811
    worker.start_log(definition("fixture:fan", 500), tmp_path / "logs")
    wait_until(lambda: [c["name"] for c in status_of(io)["clients"]] == ["MetriDeck log"], timeout=5)
    assert status_of(io)["instruments"]["fixture"]["io"]["controller_name"] is None
    with qtbot.waitSignal(worker.finished, timeout=5000) as ended:
        worker.stop_log()
    assert ended.args == ["stopped"]


def test_a_name_that_is_not_in_the_file_ends_it_before_it_begins(qtbot, worker, io, tmp_path):  # noqa: F811
    reason, lines = logged(qtbot, worker, tmp_path, definition("fixture:lid", 3, "fixture:lid is ajar"))
    assert (reason, lines) == ("failed: fixture:lid is ajar: it can be closed or open", []) and not (tmp_path / "logs").exists()


def test_one_whose_description_file_is_gone(qtbot, worker, tmp_path, monkeypatch):
    monkeypatch.setattr("metrideck.desk.log_worker.load_instruments", lambda: [InstrumentConfig("fixture", "gone-board", "COM77")])
    reason, lines = logged(qtbot, worker, tmp_path, definition("fixture:lid", 3))
    assert lines == [] and reason == "failed: the log cannot read fixture: nothing here knows the model gone-board (is its " \
                                     "description file missing?)"


def test_stop_while_the_board_is_being_opened(qtbot, worker, io, tmp_path):  # noqa: F811
    with io.io._lock:                           # (the service cannot say who is there)
        worker.start_log(definition("fixture:lid"), tmp_path / "logs")
        time.sleep(0.5)
        began = time.monotonic()
        with qtbot.waitSignal(worker.finished, timeout=5000) as ended:
            worker.stop_log()
        assert ended.args == ["stopped"] and time.monotonic() - began < 2
    assert not (tmp_path / "logs").exists()


def test_the_service_is_started_if_there_is_none(qtbot, worker, io, tmp_path, monkeypatch):  # noqa: F811
    from metrideck.desk import io_worker

    asked = []
    with monkeypatch.context() as patched:
        patched.setattr(io_worker.launch, "ensure_service", lambda **_kw: asked.append(1))
        assert logged(qtbot, worker, tmp_path, definition("fixture:lid", 1))[0] == "rows"
    assert asked == [1]


# ---- the tab ---------------------------------------------------------------------------------------------------------------
@pytest.fixture
def tab(qtbot, io, tmp_path):  # noqa: F811
    made = preset_tab(tmp_path, ())
    qtbot.addWidget(made)
    made.set_instruments([("hantek", "dso2d15"), ("fixture", "bench-fixture")], {"fixture": io.described()})
    made.resize(1200, 700)
    made.show()
    return made


def choose(tab, reading: str) -> list[str]:
    """In the row for triggers; what can be asked of it."""
    tab.trigger_reading_combo.setCurrentIndex(tab.trigger_reading_combo.findData(reading))
    return [tab.trigger_op_combo.itemText(n) for n in range(tab.trigger_op_combo.count())]


def said_by(tab) -> list[str]:
    said: list[str] = []
    tab.message.connect(said.append)
    return said


def test_every_output_and_input_is_offered(tab):
    offered = [key for key in tab.reading_checks if key.startswith("fixture:")]
    assert offered == ["fixture:dut_power", "fixture:fan", "fixture:t_board", "fixture:lid"]
    assert tab.reading_checks["fixture:lid"].text() == "lid"
    assert tab.reading_checks["fixture:lid"].toolTip() == "In the log: closed = 0, open = 1"
    assert tab.reading_checks["fixture:t_board"].toolTip() == "In °C"


def test_a_board_whose_description_is_not_known_is_not_offered(qtbot, io, tmp_path):  # noqa: F811
    tab = preset_tab(tmp_path, ())
    qtbot.addWidget(tab)
    tab.set_instruments([("hantek", "dso2d15"), ("fixture", "bench-fixture")])
    assert not [key for key in tab.reading_checks if key.startswith("fixture:")]


def test_is_with_the_names_of_the_file(tab):
    assert choose(tab, "fixture:lid") == ["is"]
    assert [tab.trigger_value_combo.itemText(n) for n in range(tab.trigger_value_combo.count())] == ["closed", "open"]
    assert tab.trigger_value_combo.isVisible() and not tab.trigger_threshold_edit.isVisible()
    tab.trigger_value_combo.setCurrentText("open")
    tab.trigger_action_combo.setCurrentIndex(tab.trigger_action_combo.findData("bookmark"))
    tab.add_trigger_button.click()
    [rule] = tab.trigger_rules()
    assert (rule.describe(), rule.action) == ("fixture:lid is open", "bookmark")
    assert tab.reading_checks["fixture:lid"].isChecked() and tab.definition().triggers == (rule,)

    for reading in ("fixture:t_board", "hantek:ch1.vpp"):
        assert choose(tab, reading) == [">", "<", "outside"]
        assert tab.trigger_threshold_edit.isVisible() and not tab.trigger_value_combo.isVisible()
    assert choose(tab, "fixture:dut_power") == ["is"]
    assert [tab.trigger_value_combo.itemText(n) for n in range(tab.trigger_value_combo.count())] == ["off", "on"]


def test_a_chosen_comparison_stays_from_one_number_to_the_next(tab):
    choose(tab, "fixture:t_board")
    tab.trigger_op_combo.setCurrentIndex(tab.trigger_op_combo.findData("outside"))
    choose(tab, "fixture:fan")
    assert tab.trigger_op_combo.currentData() == "outside" and tab.trigger_high_edit.isVisible()


def test_faster_rows_than_the_board_is_asked(tab):
    assert not tab.age_label.isVisible()
    tab.interval_spin.setValue(0.5)
    tab.reading_checks["hantek:ch1.vpp"].setChecked(True)
    assert not tab.age_label.isVisible()
    tab.reading_checks["fixture:t_board"].setChecked(True)
    assert tab.age_label.isVisible() and tab.age_label.text() == HINT
    tab.interval_spin.setValue(1.0)
    assert not tab.age_label.isVisible()


def test_a_board_that_reports_by_itself_is_never_too_slow(qtbot, make_io, tmp_path):  # noqa: F811
    rig = make_io(reads=[{"reply": "K1={dut_power} FAN={fan} T={t_board} LID={lid}"}])
    tab = preset_tab(tmp_path, ())
    qtbot.addWidget(tab)
    tab.set_instruments([("fixture", "bench-fixture")], {"fixture": rig.described()})
    tab.interval_spin.setValue(0.2)
    tab.reading_checks["fixture:t_board"].setChecked(True)
    assert tab.age_label.text() == ""


def test_a_changed_description_changes_what_is_offered(tab, io):  # noqa: F811
    for name in ("t_board", "lid"):
        tab.reading_checks[f"fixture:{name}"].setChecked(True)
    io.edit("lid", "cover")
    now = load_io_profile(io.folder / "fixture.yaml")
    tab.set_instruments([("hantek", "dso2d15"), ("fixture", "bench-fixture")], {"fixture": now})
    assert {key: box.isChecked() for key, box in tab.reading_checks.items() if key.startswith("fixture:")} == {
        "fixture:dut_power": False, "fixture:fan": False, "fixture:t_board": True, "fixture:cover": False}


def test_a_channel_whose_values_have_no_names_any_more(tab, io):  # noqa: F811
    assert choose(tab, "fixture:lid") == ["is"]
    io.edit("lid: { values: { closed: 0, open: 1 } }", "lid: { min: 0, max: 5 }")
    tab.set_instruments([("fixture", "bench-fixture")], {"fixture": load_io_profile(io.folder / "fixture.yaml")})
    assert choose(tab, "fixture:lid") == [">", "<", "outside"] and tab.reading_checks["fixture:lid"].toolTip() == ""


def test_presets_with_names(tab, monkeypatch, tmp_path):
    said = load_preset(tab, monkeypatch, definition("fixture:lid", 7, "fixture:lid is open:bookmark"), tmp_path)
    assert said == ["Loaded preset Lid"] and [r.describe() for r in tab.trigger_rules()] == ["fixture:lid is open"]
    said = load_preset(tab, monkeypatch, definition("fixture:lid", 9, "fixture:lid is ajar"), tmp_path)
    assert "fixture:lid is ajar: it can be closed or open. Nothing was changed." in said[-1] and tab.rows_spin.value() == 7


def test_a_preset_whose_board_is_not_there_names_only_that(tab, monkeypatch, tmp_path):
    said = load_preset(tab, monkeypatch, definition("relays:door", 7, "relays:door is open"), tmp_path)
    assert said == ["Log preset Lid not loaded: these readings name an instrument that is not connected: relays:door - connect "
                    "it, or take it out of the preset. Nothing was changed."]


def test_a_trigger_that_no_longer_fits_the_file_is_not_started(tab, io):  # noqa: F811
    said = said_by(tab)
    choose(tab, "fixture:lid")
    tab.add_trigger_button.click()
    io.edit("lid: { values: { closed: 0,", "lid: { values: { shut: 0,")
    tab.set_instruments([("fixture", "bench-fixture")], {"fixture": load_io_profile(io.folder / "fixture.yaml")})
    tab.start_button.click()
    assert said == ["Log: fixture:lid is closed: it can be shut or open"]


# ---- in the window ---------------------------------------------------------------------------------------------------------
def test_in_the_window_beside_the_io_tab_and_a_script(qtbot, make_window, io, connected, as_process, tmp_path):  # noqa: F811
    with as_process(OTHER_PID):
        script = io.client("ripple_test.py")
    win = make_window()
    win.config.logs_dir = tmp_path / "logs"
    win.tabs.setCurrentWidget(win.io_page)
    connected(win.io_page)
    win._on_service_status(status_of(io))
    tab = win.log_tab
    for name in ("fan", "lid"):
        tab.reading_checks[f"fixture:{name}"].setChecked(True)
    tab.interval_spin.setValue(0.2)
    tab.start_button.click()
    qtbot.waitUntil(lambda: tab.row_count() >= 2, timeout=10000)
    assert not tab.trigger_value_combo.isEnabled()
    script.set("fan", 40)
    qtbot.waitUntil(lambda: tab.table.item(tab.table.rowCount() - 1, 2).text() == "40", timeout=5000)
    row = tab.table.rowCount() - 1
    assert [tab.table.horizontalHeaderItem(n).text() for n in (2, 3)] == ["fixture.fan", "fixture.lid"]
    assert tab.table.item(row, 3).text() == "closed"
    assert script.view().controller_name == "ripple_test.py"
    with qtbot.waitSignal(win.log_worker.finished, timeout=5000):
        tab.stop_button.click()
    assert io.board.outputs["fan"] == 40.0 and script.view().controller_name == "ripple_test.py"
    assert win.log_worker.shutdown(10)
    [sidecar] = (tmp_path / "logs").glob("*.json")
    assert list(json.loads(sidecar.read_text("utf-8"))["instruments"]) == ["fixture"]


def test_what_the_window_offers(make_window, two, qtbot, connected):  # noqa: F811
    win = make_window()
    win._on_service_status(status_of(two))
    assert {"fixture:lid", "relays:door", "relays:heater"} <= set(win.log_tab.reading_checks)
    assert not {"fixture", "relays"} & {c.id for c in win.meters_page.followed()}       # nor does the watch deck in Meters


def test_a_board_that_was_just_added_is_offered_at_once(make_window, io):  # noqa: F811
    win = make_window()
    assert "fixture:lid" in win.log_tab.reading_checks and "relays:door" not in win.log_tab.reading_checks
    io.add_file("relays", MODBUS)
    io.register("relays", "relay-module", "COM8")
    win.meters_page.reload()
    assert "relays:door" in win.log_tab.reading_checks


def test_every_column_can_be_read(tab, fonts):  # noqa: F811
    names = ["fixture.t_board", "fixture.a_channel_with_a_long_name", "x"]
    tab._add_row({"row": 0, "time": "2026-12-26T17:17:26.236-05:00", "elapsed_s": 0.0,
                  "values": {names[0]: 23.5, names[1]: 1.0, names[2]: 1.0}, "words": {"x": "a long word for a value"}})
    header = tab.table.horizontalHeader()
    assert all(header.sectionSize(n) >= max(header.sectionSizeHint(n), tab.table.sizeHintForColumn(n)) for n in range(5))


def test_some_readings_of_each_instrument_are_in_sight(tab, fonts):  # noqa: F811
    tab.resize(1200, tab.minimumSizeHint().height())
    QApplication.processEvents()
    view = tab.picker.parentWidget()
    seen = [key for key, box in tab.reading_checks.items() if key.startswith("fixture:")
            and view.rect().contains(QRect(box.mapTo(view, QPoint(0, 0)), box.size()))]
    assert len(seen) == 4


def test_a_new_file_is_what_counts_from_then_on(qtbot, make_window, io, connected, tmp_path):  # noqa: F811
    old = REGISTRY.get("bench-fixture")
    win = make_window()
    win.config.logs_dir = tmp_path / "logs"
    win.tabs.setCurrentWidget(win.io_page)
    panel = connected(win.io_page)
    win._on_service_status(status_of(io))
    assert "fixture:lid" in win.log_tab.reading_checks
    io.edit("lid", "cover")
    qtbot.waitUntil(lambda: "Use the new file" in buttons(panel), timeout=2500)
    press(panel, "Use the new file")
    qtbot.waitUntil(lambda: list(panel.inputs) == ["t_board", "cover"] and panel.state() == ("green", "connected"), timeout=6000)
    REGISTRY._registrations["bench-fixture"] = old          # (the service is a process of its own: here nobody has read it)
    tab = win.log_tab
    assert "fixture:lid" not in tab.reading_checks
    tab.reading_checks["fixture:cover"].setChecked(True)
    tab.interval_spin.setValue(0.2)
    tab.start_button.click()
    qtbot.waitUntil(lambda: tab.row_count() >= 1 and tab.table.rowCount() >= 1, timeout=10000)
    assert tab.table.item(0, 2).text() == "closed"
    with qtbot.waitSignal(win.log_worker.finished, timeout=5000):
        tab.stop_button.click()
    assert win.log_worker.shutdown(10)


def test_the_options_of_a_board_count(make_window, io):  # noqa: F811
    win = make_window()
    slow = InstrumentConfig("fixture", "bench-fixture", "COM7", options=(("poll_s", 5),))
    win.io_page.set_instruments([])
    win.io_page.set_instruments([slow])
    assert win.io_page.profiles()["fixture"].settings.poll_s == 5


def test_options_that_do_not_fit_the_file_any_more(make_window, io):  # noqa: F811
    """The tab says why the board cannot be used; it is shown as its file has it."""
    win = make_window()
    win.io_page.set_instruments([])
    win.io_page.set_instruments([InstrumentConfig("fixture", "bench-fixture", "COM7", options=(("poll_s", -5),))])
    assert win.io_page.profiles()["fixture"].settings.poll_s == 1


def test_the_hint_is_as_quiet_as_the_others(tab):
    for dark in (True, False):
        tab.apply_theme(dark)
        assert tab.age_label.styleSheet() == colours.style("muted", dark)
