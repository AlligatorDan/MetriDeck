"""One Safe State button for the whole bench: always in sight, at once, and what became of every output."""
from __future__ import annotations

import os
import threading

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, QPoint, Qt, QThreadPool, QTimer  # noqa: E402
from PySide6.QtGui import QKeyEvent  # noqa: E402
from PySide6.QtWidgets import (QApplication, QDialog, QFileDialog, QLabel, QLineEdit, QMenu, QMessageBox,  # noqa: E402
                               QPushButton)

from metrideck.desk import files, window as window_module  # noqa: E402
from metrideck.desk.safe_state import SafeStateButton, SafeStateInReach, SafeStateWindow  # noqa: E402
from metrideck.errors import DsoError  # noqa: E402
from metrideck.instruments import registry  # noqa: E402
from metrideck.service.bench import BenchResult, BenchStop  # noqa: E402

from auxio.rig import TEXT  # noqa: E402

from .looks import buttons, fonts, press, says, seen  # noqa: E402,F401
from .output_rig import LOAD, SUPPLY, Panel  # noqa: E402
from .test_supplies_page import bench, config, make_window, said  # noqa: E402,F401  (fixtures)

AGAIN = "Enable again"
STOP = BenchStop((BenchResult("spd3303x", "CH1", "failed", "no answer"), BenchResult("spd3303x", "CH3", "unconfirmed"),
                  BenchResult("spd3303x", "CH2", "confirmed"), BenchResult("fixture", "dut_power", "confirmed")),
                 {"spd3303x": "psu", "fixture": "io"})


class Service:
    """What the button asks. `answer`: what comes back, or is raised, once `go` is set."""

    def __init__(self) -> None:
        self.names: list[str] = []
        self.on: list[threading.Thread] = []
        self.answer: BenchStop | Exception = STOP
        self.go = threading.Event()
        self.go.set()

    def __call__(self, name: str) -> BenchStop:
        self.names.append(name)
        self.on.append(threading.current_thread())
        assert self.go.wait(10)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def service():
    service = Service()
    yield service
    service.go.set()
    for thread in service.on:
        thread.join(5)


def lock(ident: str, revision: int, *, latched: bool = True, by: str = "MetriDeck", kind: str = "outputs", pending: int = 0) -> dict:
    """A supply, load (`outputs`) or board (`io`) as the service publishes it."""
    view = {"latched": latched, "stop_revision": revision, "controller": None, "controller_name": None, "controller_pid": 0}
    if kind == "outputs":
        view |= {"pending_stops": pending, "last_stop": {"by": by, "at": 1_800_000_000.0, "results": []}}
    else:
        view |= {"lock": {"by": by, "at": 1_800_000_000.0} if latched else None}
    return {ident: {"id": ident, "model": SUPPLY if kind == "outputs" else "bench-fixture", "state": "open", kind: view}}


def published(*entries: dict) -> dict:
    return {"protocol": 2, "instruments": {ident: e for some in entries for ident, e in some.items()}, "stopped": []}


# ---- the button --------------------------------------------------------------------------------------------------
@pytest.fixture
def button(qtbot, service):
    button = SafeStateButton(service)
    qtbot.addWidget(button)
    button.show()
    return button


def test_one_click_asks_the_service_at_once_and_not_on_this_thread(qtbot, button, service):
    service.go.clear()
    with qtbot.waitSignal(button.finished, timeout=5000) as done:
        qtbot.mouseClick(button, Qt.LeftButton)
        qtbot.waitUntil(lambda: service.names == ["MetriDeck"], timeout=2000)
        assert service.on[0] is not threading.main_thread() and button.running()
        assert not service.on[0].daemon, "MetriDeck does not end before it is through"
        service.go.set()
    assert done.args == [STOP] and not button.running()


def test_it_waits_for_no_other_work(qtbot, button, service):
    """Every thread of the pool is busy with captures and saves."""
    pool, go = QThreadPool.globalInstance(), threading.Event()
    for _ in range(pool.maxThreadCount() + 2):
        pool.start(lambda: go.wait(10))
    try:
        with qtbot.waitSignal(button.finished, timeout=2000):
            button.click()
    finally:
        go.set()
        pool.waitForDone(5000)


def test_a_second_click_is_another_one(qtbot, button, service):
    service.go.clear()
    came: list[BenchStop] = []
    button.finished.connect(came.append)
    qtbot.mouseClick(button, Qt.LeftButton)
    qtbot.mouseClick(button, Qt.LeftButton)
    qtbot.waitUntil(lambda: len(service.names) == 2, timeout=2000)
    button._answered.emit(STOP, "")                             # one of them is through
    qtbot.waitUntil(lambda: len(came) == 1, timeout=2000)
    assert button.running() and button.text() == "Safe State…"
    button._running += 1                                        # (that was none of the two)
    service.go.set()
    qtbot.waitUntil(lambda: len(came) == 3, timeout=2000)
    assert not button.running() and button.text() == "Safe State"


def test_it_shows_that_it_is_under_way_and_stays_as_wide(qtbot, fonts, button, service):  # noqa: F811
    text, width = button.text(), button.sizeHint().width()
    assert text == "Safe State"
    service.go.clear()
    with qtbot.waitSignal(button.finished, timeout=5000):
        button.click()
        assert button.text() != text and button.isEnabled() and button.sizeHint().width() == width
        service.go.set()
    assert button.text() == text


@pytest.mark.parametrize(("error", "says"), [(DsoError("no service"), "no service"), (TimeoutError(), "TimeoutError")])
def test_an_error_of_the_whole_call(qtbot, button, service, error, says):
    service.answer = error
    with qtbot.waitSignal(button.failed, timeout=5000) as failed:
        button.click()
    assert failed.args == [says] and not button.running() and button.text() == "Safe State"


def test_a_click_leaves_the_cursor_where_somebody_is_typing(qtbot, button):
    assert button.focusPolicy() == Qt.TabFocus


# ---- what became of it -------------------------------------------------------------------------------------------
@pytest.fixture
def window(qtbot):
    window = SafeStateWindow()
    qtbot.addWidget(window)
    window.enabled = []
    window.enable.connect(lambda ident, revision: window.enabled.append((ident, revision)))
    return window


def rows(window: SafeStateWindow) -> dict[str, tuple[str, bool]]:
    """What stands after each instrument, and whether it can be enabled again."""
    return {ident: (says(row), seen(row, QPushButton)[0].isEnabled()) for ident, row in window.rows.items()}


def again(window: SafeStateWindow, ident: str) -> QPushButton:
    return seen(window.rows[ident], QPushButton)[0]


def test_it_lists_every_output_what_may_be_on_first(window):
    window.show_stop(STOP)
    lines = window.text().splitlines()
    assert lines[0] == "Safe State: something may still be on"
    assert lines[1:5] == ["spd3303x CH1: MAY STILL BE ON. no answer",
                          "spd3303x CH3: was told to go off and cannot report itself: look at it",
                          "spd3303x CH2: is off", "fixture dut_power: is at its safe value"]
    assert "goes on trying" in lines[5] and "Confirm OFF" in lines[6]
    assert lines[7] == "Everything is locked: nothing is switched on or changed until you enable it again, one by one."
    assert window.isVisible() and not window.isModal()


@pytest.mark.parametrize(("results", "headline"), [
    ([("CH1", "unconfirmed"), ("CH2", "confirmed")], "Safe State: look at what cannot report itself"),
    ([("CH1", "confirmed")], "Safe State: everything is off or at its safe value"),
    ([], "Safe State: there was nothing to switch off"),
])
def test_the_headline(window, results, headline):
    window.show_stop(BenchStop(tuple(BenchResult("psu", *r) for r in results), {"psu": "psu"} if results else {}))
    assert window.text().splitlines()[0] == headline
    assert "goes on trying" not in window.text() and ("locked" in window.text()) == bool(results)


def test_only_a_supply_or_load_has_a_confirm_off(window):
    window.show_stop(BenchStop((BenchResult("fixture", "led", "unconfirmed"),), {"fixture": "io"}))
    assert "cannot report itself" in window.text() and "Confirm OFF" not in window.text()


def test_what_a_restarted_service_would_not_know(window):
    window.show_stop(BenchStop((BenchResult("psu", "CH1", "confirmed"),), {"psu": "psu"}, {"psu": "disk full"}))
    assert "psu: the Safe State could not be put on record (disk full): a restarted service would not know of it." \
        in window.text().splitlines()


def test_the_whole_call_failed(window):
    window.show_stop(STOP)
    window.show_error("the MetriDeck service does not answer")
    assert window.text().splitlines() == [
        "SAFE STATE FAILED, outputs may still be on. Switch them off at the instruments.",
        "The MetriDeck service does not answer"]
    assert window.isVisible() and not window.rows


def test_each_is_enabled_by_itself_once_its_lock_is_known(window):
    window.show_stop(STOP)
    assert rows(window) == {"spd3303x": ("spd3303x | locked", False), "fixture": ("fixture | locked", False)}
    window.set_status(published(lock("spd3303x", 2**47), lock("fixture", 7, kind="io")))
    assert {ident: can for ident, (_text, can) in rows(window).items()} == {"spd3303x": True, "fixture": True}
    assert all("locked by the Safe State of MetriDeck at " in text for text, _can in rows(window).values())
    again(window, "spd3303x").click()
    assert window.enabled == [("spd3303x", 2**47)]
    window.set_status(published(lock("spd3303x", 2**47, latched=False), lock("fixture", 7, kind="io")))
    assert rows(window)["spd3303x"] == ("spd3303x | enabled", False) and rows(window)["fixture"][1]


def test_the_locks_are_shown_at_once_if_they_are_known(window):
    window.set_status(published(lock("spd3303x", 4)))
    window.show_stop(STOP)
    assert rows(window)["spd3303x"][1] and "locked by the Safe State of" in rows(window)["spd3303x"][0]


def test_there_is_no_button_for_all_of_them(window):
    window.show_stop(STOP)
    window.set_status(published(lock("spd3303x", 4), lock("fixture", 7, kind="io")))
    assert buttons(window).count(AGAIN) == 2 and set(buttons(window)) == {AGAIN, "Close"}


def test_what_is_enabled_is_what_was_shown_when_the_button_went_down(qtbot, window):
    window.show_stop(STOP)
    window.set_status(published(lock("spd3303x", 4)))
    button = again(window, "spd3303x")
    qtbot.mousePress(button, Qt.LeftButton)
    window.set_status(published(lock("spd3303x", 5, by="soak.py", pending=1)))
    window.set_status(published(lock("spd3303x", 5, by="soak.py")))
    qtbot.mouseRelease(button, Qt.LeftButton)
    assert window.enabled == [("spd3303x", 4)], "the service refuses that one"
    qtbot.mouseClick(button, Qt.LeftButton)
    assert window.enabled[-1] == ("spd3303x", 5) and "soak.py" in rows(window)["spd3303x"][0]


@pytest.mark.parametrize("status", [None, published(), published(lock("spd3303x", 4, pending=1))])
def test_until_then_nothing_can_be_enabled(window, status):
    window.show_stop(STOP)
    window.set_status(published(lock("spd3303x", 4)))
    window.set_status(status)
    assert rows(window)["spd3303x"] == ("spd3303x | locked", False)


# ---- in the window -----------------------------------------------------------------------------------------------
@pytest.fixture
def desk(make_window, bench, service, monkeypatch):  # noqa: F811
    def make(*items):
        win = make_window(*items)
        monkeypatch.setattr(win.safe_state_button, "ask", service)
        return win
    return make


def test_it_stands_at_the_right_end_of_the_tabs_on_every_tab(qtbot, desk):
    win = desk(config(SUPPLY))
    for at in range(win.tabs.count()):
        win.tabs.setCurrentIndex(at)
        qtbot.wait(1)
        button = win.safe_state_button
        right = button.mapTo(win, QPoint(button.width(), 0)).x()
        assert button.isVisible() and win.width() - 20 <= right <= win.width(), (at, right)


def test_only_with_something_that_can_be_switched(qtbot, desk, tmp_path, monkeypatch):
    win = desk()
    assert not win.safe_state_button.isVisible()
    win._on_service_status(published(lock("fixture", 7, latched=False, kind="io")))
    assert win.safe_state_button.isVisible()
    win._on_service_status(published())
    assert not win.safe_state_button.isVisible()
    registry.add_instrument(LOAD, id=LOAD, address="tcp://192.168.1.51:5025")
    win.instruments_page._on_instruments_changed("")
    qtbot.waitUntil(win.safe_state_button.isVisible, timeout=2000)


def test_with_a_list_that_cannot_be_read_it_is_there(desk, monkeypatch):
    def broken():
        raise DsoError("instruments.json is damaged")
    win = desk()
    monkeypatch.setattr(window_module, "load_instruments", broken)
    win._look_at_the_list()
    assert win.safe_state_button.isVisible()


def test_a_board_in_the_list_is_enough(desk, tmp_path, monkeypatch):
    from metrideck.drivers.loader import REGISTRY

    folder = tmp_path / "profiles"
    folder.mkdir()
    (folder / "fixture.yaml").write_text(TEXT, encoding="utf-8")
    monkeypatch.setenv("METRIDECK_PROFILES_DIR", str(folder))
    REGISTRY.reload()
    try:
        registry.add_instrument("bench-fixture", id="fixture", port="COM7")
        assert desk().safe_state_button.isVisible()
    finally:
        monkeypatch.delenv("METRIDECK_PROFILES_DIR")
        REGISTRY.reload()


def test_a_click_shows_what_became_of_it(qtbot, desk, service):
    win = desk(config(SUPPLY))
    qtbot.mouseClick(win.safe_state_button, Qt.LeftButton)
    qtbot.waitUntil(win.safe_state_window.isVisible, timeout=2000)
    assert "spd3303x CH1: MAY STILL BE ON" in win.safe_state_window.text() and service.names == ["MetriDeck"]
    assert win.safe_state_window.parent() is win


def test_a_click_that_reaches_no_service_says_so(qtbot, desk, service):
    service.answer = DsoError("the MetriDeck service does not answer")
    win = desk(config(SUPPLY))
    qtbot.mouseClick(win.safe_state_button, Qt.LeftButton)
    qtbot.waitUntil(win.safe_state_window.isVisible, timeout=2000)
    assert win.safe_state_window.text().startswith("SAFE STATE FAILED")


def test_it_works_while_other_windows_are_open(qtbot, desk, service, bench):  # noqa: F811
    supply, _load = bench
    win = desk(config(SUPPLY))
    supply.script("ripple_test.py").set_output("CH1", True)
    win._on_service_status({"protocol": 2, "instruments": {SUPPLY: supply.published()}, "stopped": []})
    win.busy.ask(SUPPLY, "CH1")
    win.instruments_page.open_add_dialog()
    win.safe_state_window.show_stop(STOP)
    qtbot.waitUntil(lambda: win.busy.popup_of(SUPPLY).isVisible() and win.instruments_page.add_dialog.isVisible())
    try:
        qtbot.mouseClick(win.safe_state_button, Qt.LeftButton)
        qtbot.waitUntil(lambda: service.names == ["MetriDeck"], timeout=2000)
    finally:
        win.instruments_page.add_dialog.close()


def test_a_supply_is_enabled_again_from_the_window(qtbot, desk, bench):  # noqa: F811
    supply, _load = bench
    win = desk(config(SUPPLY), config(LOAD, LOAD))
    panel = Panel(qtbot, supply, win.supplies_page.panels[SUPPLY])
    panel.read()
    panel.safe_state()
    assert supply.engine.view().latched
    win.safe_state_window.show_stop(BenchStop((BenchResult(SUPPLY, "CH1", "confirmed"),), {SUPPLY: "psu"}))
    win._on_service_status({"protocol": 2, "instruments": {SUPPLY: supply.published()}, "stopped": []})
    press(win.safe_state_window.rows[SUPPLY], AGAIN)
    panel.settle()
    assert not supply.engine.view().latched


def test_after_another_safe_state_it_is_not_enabled(qtbot, desk, bench):  # noqa: F811
    supply, _load = bench
    win = desk(config(SUPPLY))
    panel = Panel(qtbot, supply, win.supplies_page.panels[SUPPLY])
    panel.read()
    panel.safe_state()
    shown = supply.engine.view().stop_revision
    supply.script("soak.py").safe_state()
    win.supplies_page.enable(SUPPLY, shown)
    panel.settle()
    assert supply.engine.view().latched and said(win, "there has been another Safe State since")


def test_enabling_what_is_not_there_does_nothing(desk):
    desk(config(SUPPLY)).supplies_page.enable("fixture", 7)


def test_closing_waits_until_it_is_through(qtbot, desk, service):
    win = desk(config(SUPPLY))
    service.go.clear()
    service.answer = BenchStop((BenchResult(SUPPLY, "CH1", "confirmed"),), {SUPPLY: "psu"})
    win.safe_state_button.click()
    win.close()
    assert win.isVisible() and said(win, "closes as soon as")
    qtbot.wait(50)
    assert win.isVisible()
    service.go.set()
    qtbot.waitUntil(lambda: not win.isVisible(), timeout=8000)
    qtbot.wait(20)
    assert not win.safe_state_window.isVisible(), "it would keep MetriDeck running unseen"


def test_the_window_of_a_safe_state_goes_with_metrideck(qtbot, desk):
    win = desk(config(SUPPLY))
    win.safe_state_window.show_stop(STOP)
    win.close()
    qtbot.waitUntil(lambda: not win.isVisible(), timeout=8000)
    assert not win.safe_state_window.isVisible()


def test_all_can_be_read(qtbot, fonts, window):  # noqa: F811
    from .looks import cut
    window.setFont(fonts)
    window.show_stop(STOP)
    window.set_status(published(lock("spd3303x", 4), lock("fixture", 7, kind="io")))
    qtbot.wait(10)
    assert cut(window) == [] and len(seen(window, QLabel)) >= 12


# ---- while a question is open ------------------------------------------------------------------------------------
def test_a_question_that_has_to_be_answered_first_has_the_button_too(qtbot, desk, service):
    """The window behind it takes no clicks until then."""
    win, seen = desk(config(SUPPLY)), []

    def while_it_is_open() -> None:
        box = QApplication.activeModalWidget()
        near = box.findChild(SafeStateInReach)
        seen.append(near is not None and near.isVisible())
        qtbot.mouseClick(near.button, Qt.LeftButton)
        seen.append(box.isVisible())                        # the question stays
        qtbot.waitUntil(lambda: service.names == ["MetriDeck"], timeout=2000)
        box.reject()
    QTimer.singleShot(150, while_it_is_open)
    box = QMessageBox(QMessageBox.Question, "Delete capture", "Really?", QMessageBox.Yes | QMessageBox.No, win)
    box.open()
    qtbot.waitUntil(lambda: not box.isVisible(), timeout=4000)
    assert seen == [True, True]


def test_a_question_asked_by_a_question_has_it_too(qtbot, desk, service):
    """The second one blocks the first, and the button below that."""
    win, seen = desk(config(SUPPLY)), []
    first = QDialog(win)
    first.open()
    qtbot.waitUntil(lambda: first.findChild(SafeStateInReach) is not None, timeout=2000)
    second = QMessageBox(QMessageBox.Question, "Replace", "Really?", QMessageBox.Yes | QMessageBox.No, first)
    second.open()
    qtbot.waitUntil(lambda: second.findChild(SafeStateInReach) is not None, timeout=2000)
    near = second.findChild(SafeStateInReach)
    assert near.isVisible()
    qtbot.mouseClick(near.button, Qt.LeftButton)
    qtbot.waitUntil(lambda: service.names == ["MetriDeck"], timeout=2000)
    second.reject()
    first.reject()
    assert seen == []


# ---- with the keyboard -------------------------------------------------------------------------------------------
def asked(service, times: int) -> bool:
    return service.names == ["MetriDeck"] * times


def test_the_keys_ask_at_once_wherever_the_cursor_is(qtbot, desk, service):
    win = desk(config(SUPPLY))
    field = QLineEdit("3.3 V", win)
    field.show()
    qtbot.keyClick(field, Qt.Key_F12, Qt.ControlModifier)
    qtbot.waitUntil(lambda: asked(service, 1), timeout=2000)
    assert field.text() == "3.3 V"

    box = QMessageBox(QMessageBox.Question, "Delete capture", "Really?", QMessageBox.Yes | QMessageBox.No, win)
    box.open()
    qtbot.keyClick(box.button(QMessageBox.No), Qt.Key_F12, Qt.ControlModifier)
    qtbot.waitUntil(lambda: asked(service, 2), timeout=2000)
    assert box.isVisible()
    box.reject()

    menu = QMenu(win)
    menu.addAction("Something")
    menu.popup(win.pos())
    qtbot.keyClick(menu, Qt.Key_F12, Qt.ControlModifier)
    qtbot.waitUntil(lambda: asked(service, 3), timeout=2000)
    menu.close()


def test_other_keys_and_a_key_that_is_held_down_do_not(qtbot, desk, service):
    win = desk(config(SUPPLY))
    for more in (Qt.NoModifier, Qt.ShiftModifier, Qt.AltModifier, Qt.ControlModifier | Qt.ShiftModifier):
        qtbot.keyClick(win, Qt.Key_F12, more)
    held = QKeyEvent(QEvent.KeyPress, Qt.Key_F12, Qt.ControlModifier, "", True)
    QApplication.sendEvent(win, held)
    qtbot.wait(50)
    assert service.names == []


def test_with_nothing_to_switch_the_keys_do_nothing(qtbot, desk, service):
    win = desk()
    qtbot.keyClick(win, Qt.Key_F12, Qt.ControlModifier)
    qtbot.wait(50)
    assert service.names == [] and not files._own, "and files are chosen in the window of the system"


def test_the_keys_are_where_people_look_for_them(desk):
    win = desk(config(SUPPLY))
    assert "Ctrl+F12" in win.safe_state_button.toolTip()
    assert any("F12" in line and "Safe State" in line for line in win.shortcut_lines())
    used = [a.shortcut().toString() for top in win.menuBar().actions() for a in top.menu().actions()]
    assert "Ctrl+F12" not in used


# ---- while a file is chosen --------------------------------------------------------------------------------------
@pytest.fixture
def picking(qtbot, desk, monkeypatch):
    """`picking(choose, act)`: what `choose` gives, while `act` does something with the window it opens."""
    from PySide6.QtWidgets import QDialog as Dialog
    monkeypatch.setattr(QFileDialog, "exec", REAL_EXEC)
    win = desk(config(SUPPLY))

    def pick(choose, act):
        def while_it_is_open() -> None:
            picker = QApplication.activeModalWidget()
            try:
                act(picker)
            finally:
                if picker.isVisible():
                    Dialog.reject(picker)
        QTimer.singleShot(300, while_it_is_open)
        return choose(win)
    return pick


REAL_EXEC = QFileDialog.exec            # (the tests of the desktop answer every dialog themselves, except here)


def test_the_button_can_be_reached_while_a_file_is_chosen(qtbot, picking, service, tmp_path):
    def act(picker) -> None:
        assert isinstance(picker, QFileDialog) and picker.testOption(QFileDialog.DontUseNativeDialog)
        near = picker.findChild(SafeStateInReach)
        assert near is not None and near.isVisible()
        qtbot.mouseClick(near.button, Qt.LeftButton)
        qtbot.waitUntil(lambda: asked(service, 1), timeout=2000)
        qtbot.keyClick(picker, Qt.Key_F12, Qt.ControlModifier)
        qtbot.waitUntil(lambda: asked(service, 2), timeout=2000)
        assert picker.isVisible()
    assert picking(lambda win: files.choose_file(win, "Open", str(tmp_path), "All files (*)"), act) == ""


def test_what_is_chosen_there(picking, tmp_path):
    there = tmp_path / "setup.json"
    there.write_text("{}")

    def take(name):
        def act(picker) -> None:
            if name is not None:
                picker.selectFile(name)
            picker.accept()
        return act
    kinds = "Layout JSON (*.json)"
    got = picking(lambda win: files.choose_file(win, "Open", str(tmp_path), kinds), take("setup.json"))
    assert got and files.Path(got) == there
    got = picking(lambda win: files.choose_new_file(win, "Save", str(tmp_path / "proposed.json"), kinds), take(None))
    assert got and files.Path(got) == tmp_path / "proposed.json"
    got = picking(lambda win: files.choose_new_file(win, "Save", str(tmp_path), kinds), take("other"))
    assert got and files.Path(got) == tmp_path / "other.json"
    got = picking(lambda win: files.choose_folder(win, "Folder", str(tmp_path)), take(None))
    assert got and files.Path(got) == tmp_path


# ---- what is on, beside the button -------------------------------------------------------------------------------
def test_what_is_on_stands_beside_the_button(qtbot, desk):
    win = desk(config(SUPPLY))
    status = published(lock(SUPPLY, 1, latched=False), lock("fixture", 2, latched=False, kind="io"))
    assert not win.what_is_on.isVisible()
    supply, board = status["instruments"][SUPPLY]["outputs"], status["instruments"]["fixture"]["io"]
    supply["outputs"] = [{"channel": "CH1", "state": "on", "responsible": "soak.py"}, {"channel": "CH2", "state": "off"}]
    win._on_service_status(status)
    assert win.what_is_on.isVisible() and win.what_is_on.text() == "1 on"
    assert win.what_is_on.toolTip() == f"{SUPPLY} CH1 is on (set by soak.py)"
    board["outputs"] = [{"channel": "fan", "state": "unknown", "value": None, "asked": 100.0, "safe": 0.0, "unit": "%"}]
    win._on_service_status(status)
    assert win.what_is_on.text() == "1 on, 1 may be on"
    qtbot.mouseClick(win.what_is_on, Qt.LeftButton)
    assert win.tabs.currentWidget() is win.supplies_page and win.supplies_page.current() == SUPPLY
    supply["outputs"] = []
    win._on_service_status(status)
    qtbot.mouseClick(win.what_is_on, Qt.LeftButton)
    assert win.tabs.currentWidget() is win.io_page
    win._on_service_status(None)
    assert not win.what_is_on.isVisible()
    right = win.safe_state_button.mapTo(win, QPoint(win.safe_state_button.width(), 0)).x()
    assert win.width() - 20 <= right <= win.width()
