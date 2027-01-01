"""The window does not close over a board that it, or a program that has ended, has left away from its safe values without
asking. Against a real service with a simulated board, and a simulated supply beside it."""
from __future__ import annotations

import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from metrideck.desk import io_closing, io_worker  # noqa: E402
from metrideck.drivers.loader import REGISTRY  # noqa: E402
from metrideck.errors import DsoError  # noqa: E402
from metrideck.outputs.sim import SimInstrument  # noqa: E402

from auxio.rig import MODBUS, TEXT, described  # noqa: E402
from service.conftest import OTHER_PID, as_process, board_text, io, make_io, other_pid, wait_until  # noqa: E402,F401  (fixtures)

from .looks import press  # noqa: E402
from .test_io_page import connected, status_of  # noqa: E402,F401  (fixture)
from .test_io_worker import holds_up, ports  # noqa: E402
from .test_output_closing import CANCEL, NO, YES, Desk  # noqa: E402

SUPPLY = "siglent-spd3303x"
PID = OTHER_PID
BLIND_FAN = {**described(TEXT)["outputs"], "fan": {**described(TEXT)["outputs"]["fan"], "readback": "none"}}


class BoardDesk(Desk):
    """`rig`: the service, with the board; `tab` is open."""

    def __init__(self, qtbot, tmp_path, monkeypatch, rig, tab: str) -> None:
        self.rig = rig
        super().__init__(qtbot, tmp_path, monkeypatch)
        self.w.tabs.setCurrentWidget(getattr(self.w, tab))

    def teardown(self) -> None:
        for board in self.rig.boards.values():
            board.silent, board.before = False, None
        super().teardown()

    @property
    def panel(self):
        return self.w.io_page.panels["fixture"]

    @property
    def outputs(self) -> dict:
        return self.rig.board.outputs

    def sets(self, name: str = "dut_power", value="on", ident: str = "fixture") -> None:
        """This window does, by its worker, as a click would."""
        worker = self.w.io_page.panels[ident].worker
        worker.ask(name, lambda board: board.set(name, value))
        self.until(lambda: self.rig.boards[ident].outputs[name] == value)
        self.until(lambda: self.rig.service._slots[ident].board.view().output(name).state != "unknown")
        self.until(lambda: not worker._jobs and not worker._busy)


@pytest.fixture
def make_desk(qtbot, tmp_path, monkeypatch, connected):  # noqa: F811
    made: list[BoardDesk] = []

    def make(rig, *, wait: bool = True, tab: str = "io_page") -> BoardDesk:
        made.append(BoardDesk(qtbot, tmp_path, monkeypatch, rig, tab))
        if wait:
            connected(made[-1].w.io_page)
        return made[-1]
    yield make
    for desk in made:
        desk.teardown()


@pytest.fixture
def desk(make_desk, io):  # noqa: F811
    return make_desk(io)


@pytest.fixture
def ended_script(as_process, io):  # noqa: F811
    """A program that has set the relay on, and has ended well."""
    def run(name: str = "ripple_test.py", **wanted):
        with as_process(PID):
            client = io.client(name)
        for output, value in (wanted or {"dut_power": "on"}).items():
            client.set(output, value)
        client.close()
        wait_until(lambda: io.io.view().controller is None, timeout=5)
    return run


# ---- what it asks about ------------------------------------------------------------------------------------------------
def test_nothing_is_asked_while_everything_is_safe(desk):
    desk.closes()
    assert desk.asked == []


def test_a_board_that_nobody_uses_is_not_connected_for_the_question(make_desk, io):  # noqa: F811
    """To open its port would restart an Arduino."""
    desk = make_desk(io, wait=False, tab="log_tab")
    desk.closes()
    assert desk.asked == [] and io.board.received == [] and ports(io) == 0


@pytest.mark.parametrize("tab", ["io_page", "log_tab"])
def test_it_asks_about_what_this_window_has_left_on(desk, tab):
    desk.sets()
    desk.sets("fan", 60.0)
    desk.w.tabs.setCurrentWidget(getattr(desk.w, tab))
    assert desk.w.close() is False, "it looks before it asks"
    desk.until(lambda: len(desk.asked) == 1)
    assert "fixture: dut_power is on, fan is 60 %\n" in desk.asked[0]
    assert "at their safe values" in desk.asked[0]


def test_it_asks_about_what_an_ended_program_has_left_on_and_says_which(desk, ended_script):
    ended_script()
    desk.close()
    assert f"fixture: dut_power is on (ripple_test.py, PID {PID})" in desk.asked[0]
    desk.closes(NO)
    assert desk.outputs["dut_power"] == "on"


def test_what_a_running_script_controls_is_its_own_business(desk, as_process, io):  # noqa: F811
    with as_process(PID):
        script = io.client("ripple_test.py")
    script.set("dut_power", "on")
    desk.closes()
    assert desk.asked == [] and desk.outputs["dut_power"] == "on"
    script.set("fan", 60)
    assert desk.outputs == {"dut_power": "on", "fan": 60.0}, "and it goes on"


def test_another_metrideck_window_is_a_running_program_too(desk, as_process, io):  # noqa: F811
    with as_process(PID):
        other = io.client("MetriDeck", kind="gui")
    other.set("dut_power", "on")
    desk.closes()
    assert desk.asked == [] and desk.outputs["dut_power"] == "on"


def test_every_board_is_looked_at(make_desk, io, connected):  # noqa: F811
    io.add_file("relays", MODBUS)
    io.register("relays", "relay-module", "COM8")
    desk = make_desk(io)
    desk.sets()
    desk.w.io_page.select("relays")
    connected(desk.w.io_page, "relays")
    desk.sets("heater", 20.0, "relays")
    desk.close()
    assert "fixture: dut_power is on\nrelays: heater is 20 %\n" in desk.asked[0]
    desk.closes(YES)
    assert desk.outputs["dut_power"] == "off" and io.boards["relays"].outputs["heater"] == 0.0


def test_an_output_that_was_found_on_is_asked_about_too(make_desk, io):  # noqa: F811
    """Nobody has set it since the service runs: its firmware starts like that, or somebody has pressed a button there."""
    io.board.change("dut_power", "on")
    desk = make_desk(io, wait=False)
    desk.until(lambda: desk.panel.outputs["dut_power"].reading.text() == "on")
    desk.close()
    assert "fixture: dut_power is on\n" in desk.asked[0]


def test_an_output_that_should_be_safe_and_does_not_say_so(desk, io):  # noqa: F811
    desk.sets()
    io.board.stuck["dut_power"] = "on"
    press(desk.panel, "All safe")
    desk.until(lambda: "MAY NOT BE AT ITS SAFE VALUE" in desk.panel.reason.text())
    desk.close()
    assert "fixture: dut_power is on\n" in desk.asked[0]


def test_it_asks_about_what_nobody_can_say_any_more(desk, io):  # noqa: F811
    desk.sets()
    io.board.silent = True
    desk.until(lambda: io.io.view().output("dut_power").state == "unknown")
    desk.close()
    assert "fixture: dut_power was set to on, and nobody can say whether it still is\n" in desk.asked[0]


def test_it_asks_about_what_an_earlier_service_has_left_on(make_desk, io):  # noqa: F811
    """It has died, the board does not answer the new one, and all that is known is what was noted down."""
    with io.client() as script:
        script.set("dut_power", "on")
        io.board.silent = True
        io.dies()
    io.start()
    desk = make_desk(io, wait=False)
    desk.close()
    assert "fixture: dut_power may not be at its safe value (off)\n" in desk.asked[0] and "fan" not in desk.asked[0]


# ---- the answers -------------------------------------------------------------------------------------------------------
def test_cancel_keeps_everything_as_it_was(desk, connected, qtbot):  # noqa: F811
    desk.sets()
    asked_while = []
    desk.while_asked = lambda: asked_while.append((desk.panel.why_not(), desk.panel.outputs["fan"].senders[0].isEnabled()))
    desk.close()
    assert asked_while == [("MetriDeck is closing", False)]
    qtbot.wait(300)
    assert desk.open and desk.outputs["dut_power"] == "on" and desk.panel.why_not() == ""
    desk.panel.outputs["fan"].field.setText("70")
    press(desk.panel.outputs["fan"], "Set")
    desk.until(lambda: desk.outputs["fan"] == 70.0)


def test_no_closes_and_leaves_the_relay_on(desk, io):  # noqa: F811
    desk.sets()
    desk.closes(NO)
    time.sleep(2.5)                                     # (longer than its timer, and than anybody needs who has crashed)
    assert desk.outputs["dut_power"] == "on" and len(desk.asked) == 1
    assert io.io.view().controller is None


def test_after_no_it_asks_again_if_something_else_has_come_on(desk, ended_script):
    """While the question was open. What has been answered No is not asked about a second time."""
    ended_script()
    desk.while_asked = lambda: ended_script("late_test.py", fan=60)
    desk.close(NO, YES)
    desk.until(lambda: len(desk.asked) == 2)
    assert "fan" not in desk.asked[0] and f"fan is 60 % (late_test.py, PID {PID})" in desk.asked[1]
    desk.until(lambda: not desk.open)
    assert desk.outputs == {"dut_power": "off", "fan": 100.0} and len(desk.asked) == 2


def test_a_value_that_moves_is_nothing_new(desk, ended_script):
    ended_script(fan=60)
    desk.while_asked = lambda: ended_script(fan=61)
    desk.closes(NO)
    assert len(desk.asked) == 1 and desk.outputs["fan"] == 61.0


def test_after_cancel_everything_is_asked_about_afresh(desk, ended_script):
    ended_script()
    desk.while_asked = lambda: ended_script("late_test.py", fan=60)
    desk.close(NO, CANCEL)
    desk.until(lambda: len(desk.asked) == 2)
    desk.until(lambda: desk.panel.why_not() == "")
    desk.close(NO)
    assert desk.asked[2] == desk.asked[1]


def test_yes_makes_it_safe_and_then_closes(desk):
    desk.sets()
    desk.sets("fan", 60.0)
    desk.closes(YES)
    assert desk.outputs == {"dut_power": "off", "fan": 100.0} and len(desk.asked) == 1 and desk.warned == []


def test_the_window_stays_open_until_the_board_has_confirmed_it(desk, io, qtbot):  # noqa: F811
    desk.sets()
    pause = holds_up(io, "K1 0")
    desk.answers = [YES]
    desk.w.close()
    desk.until(pause.inside.is_set)
    qtbot.wait(300)
    assert desk.open and desk.said("Putting the boards at their safe values")
    pause.go.set()
    desk.until(lambda: not desk.open)


def test_yes_and_the_board_does_not_do_it(desk, io):  # noqa: F811
    desk.sets()
    io.board.stuck["dut_power"] = "on"
    desk.close(YES)
    desk.until(lambda: bool(desk.warned))
    assert desk.open and "fixture dut_power: MAY NOT BE AT ITS SAFE VALUE" in desk.warned[0]
    assert "stays open" in desk.warned[0] and desk.panel.why_not() == "", "it can be tried again"


def test_yes_and_the_board_does_not_answer(desk, io):  # noqa: F811
    desk.sets()
    io.board.silent = True
    desk.close(YES)
    desk.until(lambda: bool(desk.warned))
    assert desk.open and "fixture dut_power: MAY NOT BE AT ITS SAFE VALUE" in desk.warned[0]


def test_a_script_that_takes_the_board_meanwhile_is_not_disturbed(desk, ended_script, as_process, io):  # noqa: F811
    ended_script()
    scripts = []

    def takes_it() -> None:
        with as_process(other_pid(1)):
            scripts.append(io.client("next_test.py"))
        scripts[0].set("fan", 60)
    desk.while_asked = takes_it
    desk.closes(YES)
    assert desk.outputs == {"dut_power": "on", "fan": 60.0} and not io.io.view().latched
    scripts[0].set("fan", 70)
    assert desk.warned == []


def test_not_even_if_it_takes_it_at_the_last_moment(desk, ended_script, as_process, io, monkeypatch):  # noqa: F811
    """Everything safe would be a Safe State then: it would lock the script out."""
    ended_script()
    real, scripts = io_worker.IoClient.all_safe, []

    def all_safe(client, **kw):
        with as_process(other_pid(1)):
            scripts.append(io.client("next_test.py"))
        scripts[0].set("fan", 60)
        return real(client, **kw)
    monkeypatch.setattr(io_worker.IoClient, "all_safe", all_safe)
    desk.closes(YES)
    assert desk.outputs == {"dut_power": "on", "fan": 60.0} and not io.io.view().latched
    scripts[0].set("fan", 70)


# ---- taking it out of the instrument list ------------------------------------------------------------------------------
@pytest.mark.parametrize("answer, removed", [(YES, True), (NO, False)])
def test_a_board_out_of_reach_that_may_be_on_is_asked_about_before_it_is_removed(desk, io, qtbot, answer, removed):  # noqa: F811
    desk.sets()
    io.board.silent = True
    desk.until(lambda: io.io.view().contact == "lost")
    desk.answers, gone = [answer], []
    desk.w.before_removal("fixture", lambda: gone.append(1))
    desk.until(lambda: len(desk.asked) == 1)
    assert "fixture may not be at its safe value: dut_power. MetriDeck has no contact with it." in desk.asked[0]
    qtbot.wait(200)
    assert bool(gone) is removed


def test_one_that_can_be_reached_is_not_asked_about(desk):
    """Its removal makes it safe."""
    desk.sets()
    gone = []
    desk.w.before_removal("fixture", lambda: gone.append(1))
    desk.until(lambda: bool(gone))
    assert desk.asked == []


# ---- one that cannot report itself ---------------------------------------------------------------------------------------
@pytest.fixture
def blind(make_desk, make_io):  # noqa: F811
    desk = make_desk(make_io(outputs=BLIND_FAN), wait=False)
    desk.until(lambda: desk.panel.state() == ("green", "connected"))
    return desk


def test_an_output_that_cannot_report_itself_is_for_the_person_to_look_at(blind):
    blind.sets("fan", 60.0)
    blind.closes(YES)
    assert "fixture: fan was set to 60 %" in blind.asked[0] and blind.outputs["fan"] == 100.0
    assert len(blind.asked) == 2
    assert "fixture fan: was told to go to its safe value and cannot report itself: look at it\n" in blind.asked[1]


def test_and_the_window_stays_open_if_they_do_not_say_so(blind, qtbot):
    blind.sets("fan", 60.0)
    blind.close(YES, CANCEL)
    blind.until(lambda: len(blind.asked) == 2)
    qtbot.wait(200)
    assert blind.open and blind.panel.why_not() == ""
    blind.closes()
    assert len(blind.asked) == 2, "it was told so, and that is all there is to know"


def test_one_that_nobody_has_moved_is_not_asked_about(blind):
    blind.sets()
    blind.closes(YES)
    assert len(blind.asked) == 1 and blind.asked[0].startswith("fixture: dut_power is on\n")


# ---- beside a supply -------------------------------------------------------------------------------------------------------
@pytest.fixture
def both(make_desk, make_io):  # noqa: F811
    """A desk with a supply, too. `desk.order`: what both were sent, in one row."""
    supply = SimInstrument(REGISTRY.get(SUPPLY).profile)
    rig = make_io(TEXT, power={"psu": supply})
    desk = make_desk(rig)
    desk.supply, desk.order = supply, []
    desk.sets()
    card = desk.w.supplies_page.panels["psu"]
    ch1 = card._psu_controls["CH1"]
    desk.w.tabs.setCurrentWidget(desk.w.supplies_page)
    desk.until(lambda: ch1["toggle"].isEnabled() and card._tracker.state == "verified" and bool(ch1.get("known")))
    ch1["toggle"].click()                               # (before its settings are shown, ON only reads them)
    desk.until(lambda: supply.is_on("CH1"))
    desk.until(lambda: not card.saves_pending())
    supply.hook = lambda cmd, _conn: desk.order.append(cmd)
    rig.board.before = lambda _n, line: desk.order.append(line)
    return desk


def test_the_supply_goes_off_before_the_relay_opens(both):
    both.closes(YES)
    assert "CH1 is ON" in both.asked[0] and "fixture: dut_power is on" in both.asked[0] and len(both.asked) == 1
    assert not both.supply.is_on("CH1") and both.outputs["dut_power"] == "off"
    assert both.order.index("OUTPut CH1,OFF") < both.order.index("K1 0")


def test_the_relay_opens_although_the_supply_stays_on(both):
    """As at a Safe State: one instrument that does not do as it is told does not keep the others from it."""
    both.supply.ignore("OUTPut CH1,OFF", count=20)
    both.close(YES)
    both.until(lambda: bool(both.warned))
    assert both.open and "CH1" in both.warned[0] and "dut_power" not in both.warned[0]
    assert both.outputs["dut_power"] == "off"


def test_cancel_leaves_both_on(both, qtbot):
    both.close()
    qtbot.wait(300)
    assert both.open and both.supply.is_on("CH1") and both.outputs["dut_power"] == "on"


# ---- before the question ---------------------------------------------------------------------------------------------------
def test_a_change_under_way_is_waited_for_and_no_other_one_is_begun(desk, io, qtbot):  # noqa: F811
    done = []
    desk.panel.worker.done.connect(done.append)
    pause = holds_up(io, "K1 1")
    desk.panel.worker.ask("dut_power", lambda board: board.set("dut_power", "on"))
    late = desk.panel.worker.ask("fan", lambda board: board.set("fan", 40))
    assert pause.inside.wait(5)
    desk.w.close()
    qtbot.wait(300)
    assert desk.open and desk.asked == [] and desk.said("Looking at what is on before closing")
    pause.go.set()
    desk.until(lambda: bool(desk.asked))
    assert "fixture: dut_power is on\n" in desk.asked[0] and desk.outputs["fan"] == 100.0
    assert [d.error for d in done if d.number == late] == ["not done: MetriDeck is closing"]


def test_a_check_is_stopped(make_desk, make_io):  # noqa: F811
    """It would say nothing to the board for more than 20 s, to see whether that goes safe by itself."""
    desk = make_desk(make_io(timeout_s=20))
    press(desk.panel, "Check board…")
    window = desk.panel.check_window
    window.ticks["dut_power"].setChecked(True)
    press(window, "Start")
    desk.until(lambda: desk.outputs["dut_power"] == "on")
    desk.closes()
    assert desk.asked == [] and desk.outputs["dut_power"] == "off"


def test_all_safe_just_clicked_is_waited_for(desk, io, qtbot):  # noqa: F811
    desk.sets()
    pause = holds_up(io, "K1 0")
    press(desk.panel, "All safe")
    assert pause.inside.wait(5)
    desk.w.close()
    qtbot.wait(300)
    assert desk.open and desk.asked == []
    pause.go.set()
    desk.until(lambda: not desk.open)
    assert desk.asked == []


# ---- the service is gone -----------------------------------------------------------------------------------------------------
def test_without_the_service_it_goes_by_what_is_on_record(desk, io):  # noqa: F811
    desk.sets()
    io.dies()
    desk.close()
    assert "fixture: dut_power may be on: the MetriDeck service cannot be reached" in desk.asked[0]
    desk.closes(NO)
    assert len(desk.asked) == 2 and desk.warned == []


def test_yes_starts_a_service_that_makes_it_safe(make_desk, make_io, monkeypatch):  # noqa: F811
    """The new one knows from its notes what the old one had left on."""
    io = make_io(timeout_s=None, keepalive=None)        # noqa: F811 - (one that goes safe by itself would prove nothing)
    desk = make_desk(io)
    desk.sets()
    io.dies()
    assert desk.outputs["dut_power"] == "on"

    def ensure():
        if io_worker.launch.find_service() is None:
            io.start()
        return io.endpoint
    monkeypatch.setattr(io_worker.launch, "ensure_service", ensure)
    desk.closes(YES)
    assert "dut_power may be on" in desk.asked[0] and desk.outputs["dut_power"] == "off" and desk.warned == []


def test_yes_and_no_service_can_be_started(desk, io, monkeypatch):  # noqa: F811
    desk.sets()
    io.dies()

    def ensure():
        raise DsoError("the MetriDeck service did not start")
    monkeypatch.setattr(io_worker.launch, "ensure_service", ensure)
    desk.close(YES)
    desk.until(lambda: bool(desk.warned))
    assert desk.open and "fixture dut_power: MAY NOT BE AT ITS SAFE VALUE" in desk.warned[0]
    assert "the MetriDeck service did not start" in desk.warned[0]


def test_without_the_service_and_nothing_on_nothing_is_asked(desk, io):  # noqa: F811
    io.dies()
    desk.closes()
    assert desk.asked == []


def test_a_service_that_does_not_answer_holds_nobody_up(desk, monkeypatch):
    desk.sets()
    monkeypatch.setattr(io_closing.launch, "fetch_status", lambda *_a, **_kw: None)
    desk.close()
    assert "fixture: dut_power may be on" in desk.asked[0]
