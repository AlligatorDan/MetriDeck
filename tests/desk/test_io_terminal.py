"""The terminal beside the controls of a board: every message, a line to type, or registers by number."""
from __future__ import annotations

import os
import time
from datetime import datetime

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QPushButton  # noqa: E402

from metrideck.auxio.messages import Message  # noqa: E402
from metrideck.desk import colours  # noqa: E402
from metrideck.desk.io_terminal import KEEPS, WARNING, Terminal  # noqa: E402
from metrideck.service.theme import apply_dark, apply_light, desk_stylesheet  # noqa: E402

from auxio.rig import MODBUS, profile  # noqa: E402
from service.conftest import OTHER_PID, as_process, board_text, io, make_io, wait_until  # noqa: E402,F401  (fixtures)

from .looks import cut, fonts, press, says  # noqa: E402,F401
from .test_io_page import connected, make_page, make_window, page, tell  # noqa: E402,F401
from .test_io_worker import holds_up  # noqa: E402

AT = datetime(2026, 12, 26, 12, 4, 40, 880_000).timestamp()


@pytest.fixture
def make_terminal(qtbot):
    def make(*args, **changes) -> Terminal:
        made = Terminal(profile(*args, **changes), name="fixture")
        qtbot.addWidget(made)
        made.resize(620, 560)
        made.show()
        return made
    return make


@pytest.fixture
def terminal(make_terminal):
    return make_terminal()


@pytest.fixture
def registers(make_terminal):
    """The part of the terminal of a Modbus board where somebody reads and writes them."""
    return make_terminal(MODBUS).registers


def many(first: int, count: int, cause: str = "command", way: str = ">") -> list[Message]:
    return [Message(n, AT + n / 100, way, f"K1 {n}", cause) for n in range(first, first + count)]


def lines(terminal: Terminal) -> list[str]:
    return terminal.text().splitlines()


def heard(*signals) -> list[tuple]:
    got: list[tuple] = []
    for signal in signals:
        signal.connect(lambda *args: got.append(args))
    return got


# ---- what it shows -----------------------------------------------------------------------------------------------------
def test_lines_as_the_design_shows_them(terminal):
    terminal.add([Message(1, AT, ">", "VERSION?", "typed"), Message(2, AT + 0.017, "?", "v1.3 Dec 20", "typed"),
                  Message(3, AT + 0.1, ">", "STATUS?", "routine")], 0)
    first, second = lines(terminal)                                     # the routine one is hidden at the start
    assert first.split() == ["12:04:40.880", ">", "VERSION?", "typed"]
    assert second.startswith("12:04:40.897 ? v1.3 Dec 20") and second.endswith("not in the file")
    assert first.index("typed") == second.index("not in the file")      # a column of its own


def test_with_a_modbus_module_each_says_what_it_is_about(make_terminal):
    terminal = make_terminal(MODBUS)
    terminal.add([Message(1, AT, ">", "01 05 00 00 FF 00 8C 3A", "command", "dut_power = on"),
                  Message(2, AT, "?", "01 03 02 01 90 B9 B8", "command", "dut_power = on"),
                  Message(3, AT, ">", "07 03 00 04 00 01 C5 AD", "typed", "read register 4 of device 7")], 0)
    told, late, asked = lines(terminal)
    assert told.endswith("dut_power = on") and asked.endswith("read register 4 of device 7")
    assert late.endswith("answers no question that is waiting")


def test_what_went_wrong_says_what_was_wanted(terminal):
    terminal.add([Message(1, AT, "!", "no reply within 0.5 s", "routine", "read t_board, lid")], 0)
    assert lines(terminal)[0].split(maxsplit=2)[1:] == ["!", "no reply within 0.5 s" + " " * 11 + "  read t_board, lid"]


def test_hide_routine_polling(terminal):
    """What MetriDeck asks by itself, and the answers. Never what fits nothing, what went wrong, or a new connection."""
    ways = [(">", "routine"), ("<", "routine"), ("?", "routine"), ("!", "routine"), (">", "connect"), ("<", "connect"),
            (">", "command"), ("<", "typed")]
    terminal.add([Message(n, AT, way, f"line{n}", cause) for n, (way, cause) in enumerate(ways)], 0)
    shown = [line.split()[2] for line in lines(terminal)]
    assert terminal.hide_routine.isChecked() and shown == [f"line{n}" for n in range(2, 8)]
    terminal.hide_routine.setChecked(False)
    assert [line.split()[2] for line in lines(terminal)] == [f"line{n}" for n in range(8)]
    terminal.hide_routine.setChecked(True)
    assert [line.split()[2] for line in lines(terminal)] == shown


def test_the_last_two_thousand_stay(terminal):
    """Counting what is hidden, too: it comes back with a click."""
    terminal.add(many(1, 1500, "routine"), 0)
    terminal.add(many(1501, 1000), 0)
    assert len(lines(terminal)) == 1000
    terminal.add(many(2501, 10), 0)                                     # (ten that are hidden go for them)
    assert len(lines(terminal)) == 1010
    terminal.hide_routine.setChecked(False)
    assert len(lines(terminal)) == KEEPS == 2000 and lines(terminal)[0].split()[3] == "511"
    terminal.add(many(2511, 2100), 0)
    assert len(lines(terminal)) == 2000 and lines(terminal)[0].split()[3] == "2611"


@pytest.mark.parametrize("missed, says_", [(1400, "1,400 messages were left out here"), (1, "1 message was left out here")])
def test_what_was_left_out_is_said(terminal, missed, says_):
    terminal.add(many(1, 2), 0)
    terminal.add(many(1403, 1), missed)
    assert lines(terminal)[2] == says_ and len(lines(terminal)) == 4
    terminal.hide_routine.setChecked(False)
    assert lines(terminal)[2] == says_


@pytest.mark.parametrize("text, shown", [
    ("a\tb", "a\\tb"), ("a\x00\x1b[31mb", "a\\x00\\x1b[31mb"), ("one\u2028two\x0bthree", "one\\u2028two\\x0bthree"), ("21.5 °C µ", "21.5 °C µ")])
def test_one_message_is_one_line(terminal, text, shown):
    """Whatever a board sends: no character of it starts a new line, or disappears."""
    terminal.add([Message(1, AT, "?", text, "typed")], 0)
    assert len(lines(terminal)) == 1 and shown in terminal.text()


def test_a_board_that_floods_holds_up_nobody(qtbot, terminal):
    """Three hundred messages in one answer, twenty times: a click is answered at once in between."""
    terminal.hide_routine.setChecked(False)
    button, clicked = QPushButton(terminal), []
    button.clicked.connect(lambda: clicked.append(time.perf_counter()))
    slowest = 0.0
    for n in range(20):
        terminal.add(many(1 + 300 * n, 300), 0)
        begun = time.perf_counter()
        QApplication.processEvents()
        button.click()
        slowest = max(slowest, clicked[-1] - begun)
    assert slowest < 0.1 and len(lines(terminal)) == 2000 and lines(terminal)[-1].split()[3] == "6000"


def test_it_follows_at_the_end_and_stays_where_somebody_reads(terminal):
    view = terminal.view
    bar = view.verticalScrollBar()

    def first() -> str:
        return view.firstVisibleBlock().text().split()[3]
    terminal.add(many(1, 1990), 0)
    assert bar.maximum() > 0 and bar.value() == bar.maximum()
    terminal.add(many(1991, 5), 0)
    assert bar.value() == bar.maximum()
    bar.setValue(500)
    reads = first()
    terminal.add(many(1996, 300), 0)                                    # (now some at the top are dropped)
    assert first() == reads and bar.value() < bar.maximum()
    bar.setValue(3)
    terminal.add(many(2296, 300), 0)                                    # what was read is not there any more
    assert bar.value() == 0
    bar.setValue(bar.maximum())
    terminal.add(many(2596, 3), 0)
    assert bar.value() == bar.maximum()
    bar.setValue(3)
    terminal.hide_routine.setChecked(False)                             # other lines: the newest is in sight
    assert bar.value() == bar.maximum()


def test_it_still_follows_after_a_change_of_size(terminal):
    """Or after the time in which its board was not in sight."""
    bar = terminal.view.verticalScrollBar()
    terminal.add(many(1, 200), 0)
    for height in (400, 700, 300):
        terminal.resize(620, height)
        assert bar.value() == bar.maximum() > 0
    terminal.hide()
    terminal.add(many(201, 100), 0)
    terminal.resize(620, 560)
    terminal.show()
    assert bar.value() == bar.maximum() > 0
    bar.setValue(50)
    terminal.resize(620, 400)
    assert bar.value() == 50                                            # (somebody reads there)


def test_what_is_marked_stays_marked(terminal):
    terminal.add(many(1, 3), 0)
    cursor = terminal.view.textCursor()
    cursor.setPosition(0)
    cursor.setPosition(12, cursor.MoveMode.KeepAnchor)
    terminal.view.setTextCursor(cursor)
    marked = terminal.view.textCursor().selectedText()
    terminal.add(many(4, 3), 0)
    assert terminal.view.textCursor().selectedText() == marked != ""


def test_the_colours_follow_the_theme(terminal):
    def colour(line: int) -> str:
        block = terminal.view.document().findBlockByNumber(line)
        return block.begin().fragment().charFormat().foreground().color().name()
    terminal.add([Message(1, AT, "?", "what", "typed"), Message(2, AT, "!", "no reply", "typed")], 0)
    for dark in (True, False):
        terminal.apply_theme(dark)
        assert (colour(0), colour(1)) == (colours.text("amber", dark), colours.text("red", dark))


# ---- copy, save, clear -------------------------------------------------------------------------------------------------
def test_copy_takes_what_is_shown(terminal):
    terminal.add([*many(1, 2), *many(3, 2, "routine")], 0)
    press(terminal, "Copy")
    assert QApplication.clipboard().text() == terminal.text() and len(lines(terminal)) == 2


def test_save_writes_what_is_shown(terminal, tmp_path, monkeypatch):
    path = tmp_path / "bench µ.txt"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: ("", ""))
    terminal.add([Message(1, AT, "<", "T=21.5 °C", "typed"), *many(2, 2, "routine")], 0)

    def saving():
        press(terminal, "Save…")
        dialog = next(d for d in terminal.findChildren(QFileDialog) if d.isVisible())
        assert not dialog.isModal() and "fixture" in dialog.selectedFiles()[0]
        return dialog

    dialog = saving()
    dialog.selectFile(str(path))
    dialog.accept()
    assert path.read_text("utf-8") == terminal.text() + "\n" and "°C" in terminal.text()
    dialog = saving()
    dialog.fileSelected.emit(str(tmp_path))
    dialog.reject()
    assert "could not be saved" in says(terminal)
    saving().reject()
    assert "could not be saved" not in says(terminal)


@pytest.mark.parametrize("answer", [QMessageBox.No, QMessageBox.Yes])
def test_replacing_a_transcript_keeps_the_window_available(terminal, tmp_path, answer):
    path = tmp_path / "already.txt"
    path.write_text("before")
    terminal._write(path, "after")
    prompt = terminal.findChild(QMessageBox)
    assert prompt.isVisible() and not prompt.isModal()
    prompt.button(answer).click()
    assert path.read_text() == ("after" if answer == QMessageBox.Yes else "before")


def test_clear_empties_this_view_only(terminal, make_terminal):
    other = make_terminal()
    for each in (terminal, other):
        each.add(many(1, 5), 0)
    press(terminal, "Clear")
    assert terminal.text() == "" and len(lines(other)) == 5
    terminal.hide_routine.setChecked(False)
    assert terminal.text() == ""
    terminal.add(many(6, 1), 0)
    assert len(lines(terminal)) == 1


# ---- a line to type ----------------------------------------------------------------------------------------------------
def test_the_sentence_is_always_in_sight(terminal, make_terminal):
    assert WARNING == ("The limits of the file do not hold for what you type here, and nothing makes safe what the file does not "
                       "describe.")
    for each in (terminal, make_terminal(MODBUS)):
        each.allow("the board is not connected", "the board is not connected")
        assert WARNING in says(each)


@pytest.mark.parametrize("way", ["Enter", "Send"])
def test_it_is_sent_once(qtbot, terminal, way):
    sent = heard(terminal.line)
    qtbot.keyClicks(terminal.field, "K1 1")
    if way == "Enter":
        qtbot.keyClick(terminal.field, Qt.Key_Return)
    else:
        press(terminal, "Send")
    assert sent == [("K1 1",)] and terminal.field.text() == ""
    qtbot.keyClick(terminal.field, Qt.Key_Return)                       # nothing to send
    press(terminal, "Send")
    assert sent == [("K1 1",)] and "not sent" not in says(terminal)


def test_the_arrow_keys_bring_back_earlier_lines(qtbot, terminal):
    def key(which) -> str:
        qtbot.keyClick(terminal.field, which)
        return terminal.field.text()
    for text in ("A?", "B?", "B?", "C?"):
        terminal.field.setText(text)
        key(Qt.Key_Return)
    terminal.field.setText("half a li")
    assert [key(Qt.Key_Up) for _ in range(5)] == ["C?", "B?", "A?", "A?", "A?"]
    assert [key(Qt.Key_Down) for _ in range(4)] == ["B?", "C?", "half a li", "half a li"]
    key(Qt.Key_Up)
    assert key(Qt.Key_Return) == "" and [key(Qt.Key_Up) for _ in range(2)] == ["C?", "B?"]


def test_a_refused_line_is_back_in_the_field(terminal):
    for text in ("K1 1", "K1 2"):
        terminal.field.setText(text)
        terminal.field.returnPressed.emit()
    terminal.line_is_done("K1 1", False, "the board is locked")
    assert terminal.field.text() == "K1 1" and "the board is locked" in says(terminal)
    terminal.field.setText("something new")
    terminal.line_is_done("K1 2", False, "no contact")                         # (what is typed meanwhile is not lost for that)
    assert terminal.field.text() == "something new" and "K1 2: no contact" in says(terminal)
    terminal.field.returnPressed.emit()
    assert "no contact" not in says(terminal)
    terminal.line_is_done("something new", True)
    assert terminal.field.text() == ""
    terminal.line_is_done("K1 1", True, "nobody knows whether it was done")      # (once more is not to be a mere Enter key)
    assert terminal.field.text() == "" and "K1 1: nobody knows whether it was done" in says(terminal)
    terminal.line_is_done("K1 1", False)                                # (a popup says why)
    assert terminal.field.text() == "K1 1"


def test_why_nothing_can_be_typed_just_now(qtbot, terminal):
    sent = heard(terminal.line)
    terminal.allow("the board is locked: enable it again first", "")
    terminal.field.setText("K1 1")
    send = terminal.send_button
    assert not send.isEnabled() and "locked" in send.toolTip()
    qtbot.keyClick(terminal.field, Qt.Key_Return)
    assert sent == [] and terminal.field.text() == "K1 1" and "not sent: the board is locked" in says(terminal)
    terminal.allow("", "")
    press(terminal, "Send")
    assert sent == [("K1 1",)] and "not sent" not in says(terminal)


def test_a_line_that_cannot_be_one_is_not_sent(terminal):
    sent = heard(terminal.line)
    terminal.field.setText("x" * 1001)
    terminal.field.returnPressed.emit()
    assert sent == [] and "1001 characters are too long" in says(terminal) and len(terminal.field.text()) == 1001


# ---- registers by number -----------------------------------------------------------------------------------------------
def fill(form, **fields) -> None:
    for name, value in fields.items():
        box = getattr(form, name)
        box.setCurrentText(value) if hasattr(box, "setCurrentText") else box.setText(str(value))


def table(form) -> list[list[str]]:
    return [[form.table.item(row, column).text() for column in range(form.table.columnCount())]
            for row in range(form.table.rowCount())]


def test_a_module_has_fields_and_no_line(make_terminal):
    terminal = make_terminal(MODBUS)
    assert terminal.registers.isVisible() and not terminal.field.isVisible()
    assert not make_terminal().registers.isVisible()
    form = terminal.registers
    assert [form.kind.itemText(n) for n in range(4)] == ["Holding register", "Input register", "Coil", "Discrete input"]
    assert [form.type.itemText(n) for n in range(form.type.count())] == ["uint16", "int16", "uint32", "int32", "float32"]
    assert (form.device.text(), form.kind.currentText(), form.address.text(), form.count.text()) == ("1", "Holding register", "0", "1")


def test_registers_are_read_and_the_file_says_what_they_are(registers):
    asked = heard(registers.read)
    fill(registers, address=4, count=2)
    press(registers, "Read")
    assert asked == [(1, "register", 4, 2)]
    registers.show_words(1, "register", 4, [400, 0])
    assert [registers.table.horizontalHeaderItem(n).text() for n in range(5)] == ["Address", "Manual no.", "Hex", "Value", "In the file"]
    assert table(registers) == [["4", "40005", "0190", "400", "heater = 40 %"], ["5", "40006", "0000", "0", "not listed"]]


def test_a_value_may_take_two_registers(registers):
    """They count as one. Another type shows the same words anew, without asking again."""
    asked = heard(registers.read)
    fill(registers, address=60, count=2, type="float32")
    assert registers.word_order.isVisible()
    press(registers, "Read")
    assert asked == [(1, "register", 60, 4)]
    registers.show_words(1, "register", 60, [0x3FC0, 0, 0x4120, 0])
    assert [row[:4] for row in table(registers)] == [["60", "40061", "3FC0 0000", "1.5"], ["62", "40063", "4120 0000", "10"]]
    fill(registers, type="uint16")
    assert [row[:4] for row in table(registers)][0] == ["60", "40061", "3FC0", "16320"] and len(table(registers)) == 4
    assert not registers.word_order.isVisible() and len(asked) == 1
    fill(registers, type="float32", word_order="low word first")
    registers.show_words(1, "register", 60, [0, 0x3FC0])
    assert table(registers)[0][3] == "1.5"


def test_coils_are_bits(registers):
    asked, told = heard(registers.read), heard(registers.write)
    fill(registers, kind="Coil", address=0, count=2)
    assert not registers.type.isEnabled() and registers.type.currentText() == "uint16"
    press(registers, "Read")
    registers.show_words(1, "coil", 0, [1, 0])
    assert asked == [(1, "coil", 0, 2)]
    assert table(registers) == [["0", "1", "1", "1", "dut_power = on"], ["1", "2", "0", "0", "not listed"]]
    fill(registers, value="1")
    press(registers, "Write")
    assert told == [(1, "coil", 0, [1])]
    fill(registers, kind="Holding register", type="float32")
    fill(registers, kind="Coil")                                        # one bit each, whatever type was chosen before
    press(registers, "Read")
    assert asked[1:] == [(1, "coil", 0, 2)]


@pytest.mark.parametrize("fields, value, words", [
    ({"address": 4}, "400", [400]), ({"address": 60, "type": "int16"}, "-2", [0xFFFE]),
    ({"address": 60, "type": "float32"}, "1.5", [0x3FC0, 0]),
    ({"address": 60, "type": "uint32", "word_order": "low word first"}, "65536", [0, 1])])
def test_a_register_is_written(registers, fields, value, words):
    told = heard(registers.write)
    fill(registers, device=7, value=value, **fields)
    press(registers, "Write")
    assert told == [(7, "register", fields["address"], words)]
    registers.write_is_done(True)
    assert "written at" in says(registers)
    registers.write_is_done(False, "the module has no register 60")
    assert "the module has no register 60" in says(registers) and "written at" not in says(registers)


@pytest.mark.parametrize("fields, button, why", [
    ({"count": 200}, "Read", "at most 125 registers in one question, not 200"),
    ({"count": 63, "type": "float32"}, "Read", "at most 125 registers in one question, not 126"),
    ({"count": 0}, "Read", "at least one register has to be asked for"),
    ({"device": 0}, "Read", "device"), ({"device": "x"}, "Read", "device: x is no whole number"),
    ({"address": ""}, "Read", "address: a number is missing"), ({"address": 65535, "count": 2}, "Read", "addresses go from 0 to 65535"),
    ({"value": "70000"}, "Write", "70000 cannot stand in a"), ({"value": ""}, "Write", "there is no value to write"),
    ({"value": "2", "kind": "Coil"}, "Write", "2 cannot stand in a"),
    ({"value": "1", "address": 65535, "type": "uint32"}, "Write", "addresses go from 0 to 65535")])
def test_what_cannot_be_is_refused_at_the_field(registers, fields, button, why):
    sent = heard(registers.read, registers.write)
    fill(registers, **fields)
    press(registers, button)
    assert sent == [] and why in says(registers)
    fill(registers, device=1, address=4, count=1, kind="Holding register", type="uint16", value="1")
    press(registers, button)
    assert why not in says(registers) and len(sent) == 1


@pytest.mark.parametrize("kind", ["Discrete input", "Input register"])
def test_some_can_only_be_read(qtbot, registers, kind):
    told = heard(registers.write)
    fill(registers, kind=kind, value="1")
    assert not registers.write_button.isEnabled() and "can only be read" in registers.write_button.toolTip()
    qtbot.keyClick(registers.value, Qt.Key_Return)
    assert told == [] and "can only be read" in says(registers)
    fill(registers, kind="Coil")
    assert registers.write_button.isEnabled() and registers.write_button.toolTip() == ""


def test_reading_is_no_change(make_terminal):
    """Beside a script, and while a Safe State locks the board."""
    terminal = make_terminal(MODBUS)
    form = terminal.registers
    terminal.allow("the board is locked: enable it again first", "")
    assert form.read_button.isEnabled() and not form.write_button.isEnabled() and "locked" in form.write_button.toolTip()
    terminal.allow("the board is not connected", "the board is not connected")
    assert not form.read_button.isEnabled() and "not connected" in form.read_button.toolTip()


def test_a_question_without_an_answer_says_so(registers):
    fill(registers, device=7)
    press(registers, "Read")
    registers.show_words(1, "register", 4, [1])
    registers.read_failed("no reply within 0.5 s")
    assert "no reply within 0.5 s" in says(registers) and table(registers) == []


def test_another_description_changes_the_kind_of_terminal(make_terminal):
    terminal = make_terminal()
    terminal.add(many(1, 3), 0)
    terminal.use(profile(MODBUS))
    assert terminal.registers.isVisible() and not terminal.field.isVisible() and len(lines(terminal)) == 3
    fill(terminal.registers, address=17)
    terminal.use(profile(MODBUS, display_name="Another name"))
    assert terminal.registers.address.text() == "17"


# ---- with a board ------------------------------------------------------------------------------------------------------
def shows(terminal: Terminal, text: str) -> bool:
    return text in terminal.text()


def test_a_typed_line_reaches_the_board_and_its_answer_comes_back(page, io, qtbot):  # noqa: F811
    panel = page.panels["fixture"]
    panel.terminal.field.setText("K1 1")
    press(panel.terminal, "Send")
    qtbot.waitUntil(lambda: panel.outputs["dut_power"].reading.text() == "on", timeout=5000)
    qtbot.waitUntil(lambda: shows(panel.terminal, "< OK"), timeout=3000)
    typed = next(line for line in lines(panel.terminal) if "> K1 1" in line)
    assert typed.endswith("typed") and io.board.outputs["dut_power"] == "on"
    press(panel, "All safe")
    qtbot.waitUntil(lambda: io.board.outputs["dut_power"] == "off", timeout=5000)


def test_what_was_typed_goes_safe_with_the_window(page, io, qtbot):  # noqa: F811
    panel = page.panels["fixture"]
    panel.terminal.field.setText("K1 1")
    press(panel.terminal, "Send")
    qtbot.waitUntil(lambda: panel.worker.in_control() and io.board.outputs["dut_power"] == "on", timeout=5000)
    for client in (panel.worker._look, panel.worker._changes):
        client.abort()                                                  # (its process ends without a word)
    qtbot.waitUntil(lambda: io.board.outputs["dut_power"] == "off", timeout=5000)


def test_a_line_that_may_have_been_sent_is_not_a_mere_enter_away(page, io, qtbot):  # noqa: F811
    """The connection to the board breaks with it."""
    panel = page.panels["fixture"]
    panel.terminal.field.setText("K1 1")
    io.board.before = lambda _n, sent: io.board.unplug(1.0) if sent == "K1 1" else None
    press(panel.terminal, "Send")
    qtbot.waitUntil(lambda: "K1 1: " in says(panel.terminal), timeout=8000)
    assert panel.terminal.field.text() == ""


def test_what_was_said_about_a_script_is_over_with_the_next_try(page, io, qtbot):  # noqa: F811
    """For lines and registers, too."""
    panel, tried = page.panels["fixture"], []
    panel.changing.connect(lambda: tried.append(1))
    panel._type("K1 0")
    panel._write_register(1, "register", 4, [1])
    assert len(tried) == 2
    panel._read_registers(1, "register", 4, 1)
    assert len(tried) == 2
    qtbot.waitUntil(lambda: not panel._answers, timeout=5000)


def test_a_script_has_the_board(page, io, as_process, qtbot):  # noqa: F811
    """The popup, and the line is still there."""
    with as_process(OTHER_PID):
        script = io.client("ripple_test.py")
    script.set("fan", 40)
    tell(page, io)
    panel = page.panels["fixture"]
    panel.terminal.field.setText("K1 1")
    press(panel.terminal, "Send")
    qtbot.waitUntil(lambda: page.programs.popup_of("fixture") is not None, timeout=5000)
    popup = page.programs.popup_of("fixture")
    assert "ripple_test.py is using fixture" in says(popup) and "The line was not sent" in says(popup)
    assert panel.terminal.field.text() == "K1 1" and io.board.outputs["dut_power"] == "off"
    script.all_safe()


def test_registers_beside_a_script(make_page, make_io, connected, as_process, qtbot):  # noqa: F811
    rig = make_io(MODBUS)
    tab = make_page(rig)
    panel = connected(tab)
    with as_process(OTHER_PID):
        script = rig.client("ripple_test.py")
    script.set("heater", 40)
    tell(tab, rig)
    form = panel.terminal.registers
    fill(form, address=4)
    press(form, "Read")
    qtbot.waitUntil(lambda: table(form) == [["4", "40005", "0190", "400", "heater = 40 %"]], timeout=5000)
    assert script.view().controller == script.session and tab.programs.popup_of("fixture") is None
    qtbot.waitUntil(lambda: not panel.worker.in_control(), timeout=3000)
    fill(form, value="500")
    press(form, "Write")
    qtbot.waitUntil(lambda: tab.programs.popup_of("fixture") is not None, timeout=5000)
    assert "The register was not written" in says(tab.programs.popup_of("fixture"))
    script.all_safe()
    script.close()
    tab.programs.popup_of("fixture").hide()
    qtbot.waitUntil(lambda: rig.io.view().controller is None, timeout=5000)
    press(form, "Write")
    qtbot.waitUntil(lambda: panel.outputs["heater"].reading.text() == "50 %" and "written at" in says(form), timeout=5000)
    fill(form, device=7)
    press(form, "Read")
    qtbot.waitUntil(lambda: "no reply" in says(form), timeout=5000)
    qtbot.waitUntil(lambda: any("!" in line and "no reply" in line and "device 7" in line for line in lines(panel.terminal)), timeout=3000)
    press(panel, "All safe")
    qtbot.waitUntil(lambda: rig.io.view().controller is None, timeout=5000)


def test_each_message_once_whatever_happens_to_the_connection(page, io, qtbot):  # noqa: F811
    """The tab is left and opened again, and while it is not in sight a script talks to the board."""
    panel = page.panels["fixture"]
    panel.terminal.hide_routine.setChecked(False)
    qtbot.waitUntil(lambda: len(lines(panel.terminal)) > 5, timeout=5000)
    page.on_tab_left()
    with io.client("ripple_test.py") as script:
        script.set("fan", 40)
        script.set("fan", 100)
    page.on_tab_entered()
    qtbot.waitUntil(lambda: shows(panel.terminal, "FAN 40"), timeout=5000)
    qtbot.wait(300)
    numbers = [m.number for m in panel.terminal.view.kept]
    assert numbers == list(range(1, numbers[-1] + 1))


def test_after_a_restart_of_the_service_they_begin_anew(page, io, qtbot):  # noqa: F811
    """Also if there have been more of them by then than before."""
    panel = page.panels["fixture"]
    panel.terminal.hide_routine.setChecked(False)
    kept = panel.terminal.view.kept
    qtbot.waitUntil(lambda: len(kept) > 5, timeout=5000)
    page.on_tab_left()
    qtbot.waitUntil(lambda: panel.worker._look is None, timeout=5000)
    before, last = len(kept), kept[-1].number
    io.dies()
    io.start()
    with io.client("ripple_test.py") as script:
        while len(io.io.messages.after(0)[0]) < last + 5:
            script.refresh()
    page.on_tab_entered()
    qtbot.waitUntil(lambda: [m.number for m in kept][before:][:3] == [1, 2, 3], timeout=15000)


def test_a_check_is_not_disturbed(make_page, make_io, connected, qtbot):  # noqa: F811
    """A message would start the timer of its firmware again."""
    rig = make_io(MODBUS)
    panel = connected(make_page(rig))
    release = holds_up(rig, "01 05 00 00 FF 00")
    press(panel, "Check board…")
    panel.check_window.ticks["dut_power"].setChecked(True)
    press(panel.check_window, "Start")
    qtbot.waitUntil(lambda: panel.check_window.running, timeout=3000)
    form = panel.terminal.registers
    for button in (form.read_button, form.write_button):
        assert not button.isEnabled() and "being checked" in button.toolTip()
    release.go.set()
    press(panel.check_window, "Stop")
    qtbot.waitUntil(lambda: not panel.check_window.running and form.read_button.isEnabled(), timeout=10000)


# ---- side by side ------------------------------------------------------------------------------------------------------
def _settle_layout() -> None:
    """Drain cascaded Qt polish, splitter-resize, and layout passes before measuring widgets."""
    for _ in range(3):
        QApplication.sendPostedEvents(None, 0)
        QApplication.processEvents()


@pytest.mark.parametrize("module", [False, True])
def test_there_is_room_for_both(fonts, make_window, make_io, connected, qapp, module):  # noqa: F811
    """Fifty channels in a window of 1280 x 800."""
    qapp.setFont(fonts)
    if module:
        make_io(MODBUS, inputs={f"input_{n}": {"register": 100 + n, "unit": "V", "min": 0, "max": 10} for n in range(48)})
    else:
        make_io(inputs={f"input_{n}": {"unit": "V", "min": 0, "max": 10} for n in range(48)},
                reads=[{"send": "STATUS?", "reply": "K1={dut_power} FAN={fan}"},
                       {"send": "INPUTS?", "reply": " ".join(f"I{n}={{input_{n}}}" for n in range(48))}])
    win = make_window()
    win.resize(1280, 800)
    win.show()
    win.show_instrument("fixture")
    panel = win.io_page.panels["fixture"]
    connected(win.io_page)
    _settle_layout()
    line = panel.terminal.registers.read_button if module else panel.terminal.field
    assert panel.scroll.width() >= 480 and panel.terminal.width() >= 480
    assert panel.rect().contains(line.mapTo(panel, QPoint(0, line.height()))) and line.isVisible()
    assert panel.scroll.horizontalScrollBar().maximum() == 0
    assert cut(panel.terminal) == []


LONG = "relay_for_the_supply_of_slot"


def test_long_names_get_the_room_they_need(fonts, make_window, make_io, connected, qapp):  # noqa: F811
    """What somebody has dragged stays as it is."""
    qapp.setFont(fonts)
    make_io(outputs={f"{LONG}_{n:02d}": {"send": f"R{n} {{value}}", "reply": "OK", "values": {"off": 0, "constant_current": 1, "sweep": 2},
                                         "safe": "off"} for n in range(20)}, inputs={},
            reads=[{"send": "RS?", "reply": " ".join(f"{{{LONG}_{n:02d}}}" for n in range(20))}])
    win = make_window()
    win.resize(1280, 800)
    win.show()
    win.show_instrument("fixture")
    panel = win.io_page.panels["fixture"]
    connected(win.io_page)
    _settle_layout()
    assert panel.scroll.horizontalScrollBar().maximum() == 0 and cut(panel.scroll.widget()) == []
    assert panel.terminal.width() >= 480
    win.resize(1100, 800)                                               # not enough for both
    _settle_layout()
    assert panel.terminal.width() >= 480 and panel.scroll.horizontalScrollBar().maximum() > 0
    assert cut(panel.scroll.widget()) == []                             # (it can be scrolled to)
    win.resize(1600, 800)                                               # enough for halves
    _settle_layout()
    assert abs(panel.scroll.width() - panel.terminal.width()) <= 2
    panel.split.moveSplitter(900, 1)
    dragged = panel.split.sizes()
    win.resize(1610, 800)
    _settle_layout()
    assert panel.scroll.width() >= 895 and dragged[0] >= 895


def test_in_a_narrow_window_one_stands_below_the_other(fonts, make_window, make_io, connected, qapp):  # noqa: F811
    """There, too, some messages can be read, with all the fields for registers above them."""
    qapp.setFont(fonts)
    make_io(MODBUS)
    win = make_window()
    win.resize(900, 760)
    win.show()
    win.show_instrument("fixture")
    panel = win.io_page.panels["fixture"]
    connected(win.io_page)
    panel.terminal.registers.read_failed("no reply within 0.5 s")
    _settle_layout()
    assert win.width() == 900 and panel.terminal.y() > panel.scroll.y() + panel.scroll.height()
    assert panel.terminal.view.viewport().height() >= 5 * panel.terminal.view.fontMetrics().lineSpacing()
    assert panel.scroll.height() >= 150 and cut(panel.terminal) == []


@pytest.mark.parametrize("dark", [True, False])
def test_between_the_two_is_the_window(make_page, make_io, connected, qapp, dark):  # noqa: F811
    """No strip of another colour."""
    (apply_dark if dark else apply_light)(qapp)
    try:
        page = make_page(make_io())  # noqa: F811
        page.setStyleSheet(desk_stylesheet(dark))
        for width in (1280, 900):                                       # side by side, and one below the other
            page.resize(width, 800)
            panel = connected(page)
            QApplication.processEvents()
            picture = panel.grab().toImage()
            gap = panel.split.mapTo(panel, panel.split.handle(1).geometry().center())
            assert picture.pixelColor(gap) == picture.pixelColor(panel.width() // 2, panel.words.y() + 2)
    finally:
        apply_dark(qapp)

