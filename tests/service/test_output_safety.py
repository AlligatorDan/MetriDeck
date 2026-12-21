"""The service switches off what a client left on when it ends without saying so, and lets Safe State through."""
from __future__ import annotations

import threading
import time

import pytest
from click.testing import CliRunner

from metrideck.drivers import scpi_profile
from metrideck.drivers.loader import REGISTRY
from metrideck.drivers.scpi_profile import ScpiProfileDriver, make_fake_profile_driver
from metrideck.errors import ControlEnded, DsoError, NotInControl, Preempted, SafeStateError
from metrideck.fake import FakeTransport
from metrideck.instruments.registry import HANTEK, InstrumentConfig
from metrideck.service import server as server_module
from metrideck.service.client import RemoteScpiTransport, RemoteTransport

from .conftest import wait_until


class Supply:
    """A simulated SPD3303X behind a real service. `on(ch)` is what the simulated supply is really doing."""

    def __init__(self, make_service) -> None:
        self.profile = REGISTRY.get("siglent-spd3303x").profile
        self._sim = make_fake_profile_driver(self.profile)
        self.link = self._sim.transport
        self.opens = 0
        self.broken = False
        inner = self.link._handler

        def handler(cmd: str):
            if self.broken:
                raise DsoError("cable pulled")
            return inner(cmd)

        self.link._handler = handler
        config = InstrumentConfig("spd1", "siglent-spd3303x", address="tcp://127.0.0.1:5025")
        self.service, self.endpoint = make_service(
            lambda _res, _ms: FakeTransport(), instruments=[HANTEK, config], open_fluke_link=self._open)
        self.slot = self.service._slots["spd1"]

    def _open(self, _config):
        self.opens += 1
        return self.link

    def on(self, ch: str) -> bool:
        return self._sim._fake_state["channels"][ch]["on"]

    def connect(self, name: str = "script", **options) -> ScpiProfileDriver:
        transport = RemoteScpiTransport.connect(self.endpoint, "spd1", name=name, **options)
        drv = ScpiProfileDriver(self.profile, transport, sleep=lambda _s: None)
        drv._reopen = lambda: RemoteScpiTransport.connect(self.endpoint, "spd1", name=name, **options)
        return drv

    def settled(self) -> None:
        """Every connection that ended has been dealt with."""
        wait_until(lambda: not self.service._conns, timeout=5)
        for thread in list(self.service._threads):
            if thread.name == "scope-service-conn":
                thread.join(10)


@pytest.fixture
def supply(make_service):
    return Supply(make_service)


def _crash(drv: ScpiProfileDriver) -> None:
    drv.transport._remote.abort()           # the socket closes and no `bye` was sent, as when a process is killed


def test_outputs_of_a_client_that_crashed_are_switched_off(supply):
    script = supply.connect()
    script.set_output("CH1", True)
    script.set_output("CH3", True)
    _crash(script)
    supply.settled()
    assert (supply.on("CH1"), supply.on("CH3")) == (False, False)


def test_outputs_of_a_client_that_closed_properly_stay_on(supply):
    script = supply.connect()
    script.set_output("CH1", True)
    script.close()
    supply.settled()
    assert supply.on("CH1")


def test_a_client_can_opt_out(supply):
    script = supply.connect(keep_outputs_on=True)
    script.set_output("CH1", True)
    _crash(script)
    supply.settled()
    assert supply.on("CH1")


def test_only_the_crashed_clients_own_outputs_are_switched_off(supply):
    other, script = supply.connect("other"), supply.connect()
    other.set_output("CH2", True)
    other.close()                           # a proper end: CH2 is left on on purpose
    script.set_output("CH1", True)
    _crash(script)
    supply.settled()
    assert (supply.on("CH1"), supply.on("CH2")) == (False, True)


def test_a_crashed_clients_outputs_go_off_while_another_client_holds_the_supply(supply):
    script, other = supply.connect(), supply.connect("other")
    script.set_output("CH1", True)
    with other.transport.hold():
        _crash(script)
        wait_until(lambda: not supply.on("CH1"), timeout=10)
    other.close()


def test_the_link_is_opened_again_to_switch_off(supply):
    script = supply.connect()
    script.set_output("CH1", True)
    assert supply.slot.idle_close()
    opens = supply.opens
    _crash(script)
    supply.settled()
    assert not supply.on("CH1")
    assert supply.opens == opens + 1


def test_the_status_says_when_an_output_could_not_be_switched_off(supply):
    script = supply.connect()
    script.set_output("CH1", True)
    supply.broken = True
    _crash(script)
    supply.settled()
    assert "CH1 may still be ON" in supply.slot.public()["error"]


def test_stopping_the_service_switches_off_what_its_clients_left_on(supply):
    script = supply.connect()
    script.set_output("CH1", True)
    supply.service.stop()
    assert not supply.on("CH1")


def test_an_override_switches_off_the_outputs_of_the_client_it_ends(supply):
    script = supply.connect()
    desk = RemoteTransport.connect(supply.endpoint, name="desk", kind="gui", protocol=2, instrument="spd1")
    with script.transport.hold():
        script.set_output("CH1", True)
        desk.override()
        assert not supply.on("CH1")
    desk.close()


def test_an_override_ends_a_program_that_controls_the_supply_without_holding_it(supply):
    script = supply.connect()
    script.set_output("CH1", True)
    desk = RemoteTransport.connect(supply.endpoint, name="desk", kind="gui", protocol=2, instrument="spd1")
    assert desk.override()["name"] == "script"
    assert not supply.on("CH1")
    with pytest.raises(Preempted):
        script.read_output("CH1")
    other = supply.connect("other")
    other.set_output("CH1", True)
    assert supply.on("CH1")
    other.close()
    desk.close()


# ---- one program controls a supply or load --------------------------------------------------------------

def test_another_program_can_read_but_not_change_a_controlled_supply(supply):
    script, other = supply.connect(), supply.connect("other")
    script.set_output("CH1", True)
    sent = len(supply.link.commands)
    for change in (lambda: other.set_voltage("CH1", 1.0), lambda: other.set_output("CH2", True),
                   lambda: other.transport.write("*RST"), other.preserved().__enter__):
        with pytest.raises(NotInControl, match=r"script \(PID \d+\)"):
            change()
    assert supply.link.commands[sent:] == []
    assert other.read_output("CH1").output_on is True
    script.close()
    other.set_output("CH2", True)
    assert supply.on("CH2")
    other.close()


@pytest.mark.parametrize("cmd", ["*IDN?;OUTPut CH1,ON", "OUTPut CH1,ON"])
@pytest.mark.parametrize("ask", ["query", "query_binary"])
def test_a_command_sent_as_a_question_needs_control_too(supply, cmd, ask):
    script, other = supply.connect(), supply.connect("other")
    script.set_voltage("CH1", 5.0)
    with pytest.raises(NotInControl):
        getattr(other.transport, ask)(cmd)
    assert cmd not in supply.link.commands
    script.close()
    other.close()


def test_anybody_may_switch_off_and_that_ends_the_other_programs_control(supply):
    script, other = supply.connect(), supply.connect("other")
    script.set_output("CH1", True)
    other.set_output("CH1", False)
    assert not supply.on("CH1")
    for change in (lambda: script.set_output("CH1", True), lambda: script.set_voltage("CH1", 1.0)):
        with pytest.raises(ControlEnded, match="other"):
            change()
    script.read_output("CH1")
    script.set_output("CH1", False)
    script.close()
    again = supply.connect()
    again.set_output("CH1", True)
    assert supply.on("CH1")
    again.close()
    other.close()


def test_a_safe_state_ends_control_until_the_supply_is_opened_again(supply):
    script, desk = supply.connect(), supply.connect("desk")
    script.set_output("CH1", True)
    desk.emergency_off()
    with pytest.raises(ControlEnded, match="[Oo]pen"):
        script.set_output("CH1", True)
    assert not supply.on("CH1")
    script.regain_control()             # what a person's new click does
    script.set_output("CH1", True)
    assert supply.on("CH1")
    script.close()
    desk.close()


def test_a_programs_own_emergency_off_does_not_end_its_control(supply):
    script = supply.connect()
    script.set_output("CH1", True)
    script.emergency_off()
    assert not supply.on("CH1")
    script.set_output("CH1", True)
    assert supply.on("CH1")
    script.close()


def test_control_is_given_back_only_with_nothing_left_on(supply):
    script, other = supply.connect(), supply.connect("other")
    script.set_output("CH1", True)
    assert script.release_control() is False
    with pytest.raises(NotInControl):
        other.set_voltage("CH2", 1.0)
    script.set_output("CH1", False)
    assert script.release_control() is True
    other.set_voltage("CH2", 1.0)
    script.close()
    other.close()


def _meanwhile(drv: ScpiProfileDriver, text: str, do) -> None:
    """Run `do()` once, just before `drv` sends the first command containing `text`."""
    for name in ("write", "query"):
        inner = getattr(drv.transport, name)

        def call(cmd: str, inner=inner):
            if text in cmd and done == []:
                done.append(cmd)
                do()
            return inner(cmd)

        setattr(drv.transport, name, call)
    done: list[str] = []


def test_an_on_is_not_repeated_after_somebody_elses_safe_state(supply):
    script, desk = supply.connect(), supply.connect("desk")
    _meanwhile(script, "SYSTem:STATus?", desk.emergency_off)
    with pytest.raises(DsoError):
        script.set_output("CH1", True)
    assert not supply.on("CH1")
    script.close()
    desk.close()


@pytest.mark.parametrize("stop", ["emergency_off", "safe_state"])
def test_an_operation_overtaken_by_a_safe_state_does_not_switch_on(supply, stop):
    script, desk = supply.connect(), supply.connect("desk")
    _meanwhile(script, "CH1:CURRent 0.5", getattr(desk, stop))
    with pytest.raises(ControlEnded):
        script.apply_output("CH1", volts=5.0, amps=0.5, on=True)
    assert "OUTPut CH1,ON" not in supply.link.commands
    script.close()
    desk.close()


def test_two_operations_at_once_are_both_overtaken_by_a_safe_state(supply):
    script, desk = supply.connect(), supply.connect("desk")
    at_on, go_on = threading.Event(), threading.Event()
    write = script.transport.write

    def gate(cmd: str) -> None:
        if cmd.startswith("OUTPut CH1,ON"):
            at_on.set()
            assert go_on.wait(8)
        write(cmd)

    script.transport.write = gate
    refused = []

    def apply(ch: str) -> None:
        try:
            script.apply_output(ch, volts=4.0, on=True)
        except DsoError as e:
            refused.append(str(e))

    threads = [threading.Thread(target=apply, args=(ch,)) for ch in ("CH1", "CH2")]
    threads[0].start()
    assert at_on.wait(5)
    threads[1].start()
    desk.emergency_off()
    go_on.set()
    for thread in threads:
        thread.join(10)
    assert len(refused) == 2
    assert not supply.on("CH1") and not supply.on("CH2")
    script.close()
    desk.close()


def test_preserved_does_not_switch_back_on_after_somebody_elses_safe_state(supply):
    script, desk = supply.connect(), supply.connect("desk")
    script.set_output("CH1", True)
    with pytest.raises(DsoError, match="not restored"):
        with script.preserved():
            desk.emergency_off()
    assert not supply.on("CH1")
    script.close()
    desk.close()


def test_preserved_leaves_the_supply_to_the_program_that_controls_it_now(supply):
    script, other = supply.connect(), supply.connect("other")
    script.set_output("CH1", True)
    with pytest.raises(DsoError, match="not restored"):
        with script.preserved():
            other.set_output("CH1", False)
            other.apply_output("CH2", volts=2.0, on=True)
    assert supply.on("CH2") and supply._sim._fake_state["channels"]["CH2"]["v_set"] == 2.0
    script.close()
    other.close()


def test_preserved_does_not_undo_its_own_safe_state(supply):
    script = supply.connect()
    script.set_output("CH1", True)
    with pytest.raises(DsoError, match="left OFF|not switched on"):
        with script.preserved():
            script.safe_state()
    assert not supply.on("CH1")
    script.close()


def test_a_drivers_own_off_does_not_stop_its_next_step(supply):
    script = supply.connect()
    script.set_output("CH1", True)
    with script.preserved():
        script.set_output("CH1", False)
    assert supply.on("CH1")
    script.close()


def test_what_the_service_switched_off_after_a_crash_is_not_switched_back_on(supply):
    crashed, script = supply.connect("crashed"), supply.connect()
    crashed.set_output("CH1", True)
    crashed.set_output("CH2", True)
    script.set_output("CH1", False)         # ends its control; it still answers for CH2
    with pytest.raises(DsoError, match="not restored"):
        with script.preserved():
            _crash(crashed)
            wait_until(lambda: not supply.on("CH2"), timeout=5)
    assert not supply.on("CH2")
    script.close()


def test_preserved_does_not_switch_on_over_a_connection_opened_since(supply):
    script, desk = supply.connect(), supply.connect("desk")
    script.set_output("CH1", True)
    with pytest.raises(DsoError, match="CH1"):
        with script.preserved():
            desk.emergency_off()
            _crash(script)
            script._reopen = lambda: supply.link        # the service is gone: a direct connection
    assert not supply.on("CH1")
    desk.close()


def test_connecting_again_keeps_the_protection_of_what_is_on(supply):
    script = supply.connect()
    script.set_output("CH1", True)
    script.reconnect()                      # not a proper end: nobody would answer for CH1 any more
    wait_until(lambda: not supply.on("CH1"), timeout=5)
    script.set_output("CH1", True)
    _crash(script)
    supply.settled()
    assert not supply.on("CH1")


def test_an_older_client_is_held_to_the_same_rule(supply):
    """It only knows `scpi_write`: its first one takes control, and a safe state ends it."""
    old, desk = RemoteScpiTransport.connect(supply.endpoint, "spd1", name="old"), supply.connect("desk")
    old.write("OUTPut CH1,ON")
    with pytest.raises(NotInControl, match="old"):
        desk.set_voltage("CH1", 1.0)
    desk.emergency_off()
    with pytest.raises(DsoError):
        old.write("OUTPut CH1,ON")
    assert not supply.on("CH1")
    old.close()
    desk.close()


# ---- who answers for an output ----------------------------------------------------------------------------

def _ignore(supply, text: str):
    """The supply loses commands containing `text`. Returns what makes it listen again."""
    inner = supply.link._handler
    supply.link._handler = lambda cmd: None if text in cmd else inner(cmd)
    return lambda: setattr(supply.link, "_handler", inner)


@pytest.mark.parametrize("options", [{}, {"keep_outputs_on": True}])
def test_an_off_that_did_nothing_is_tried_again_when_its_client_crashes(supply, options):
    script = supply.connect(**options)
    script.set_output("CH1", True)
    listen = _ignore(supply, "OUTPut CH1,OFF")
    with pytest.raises(DsoError):
        script.set_output("CH1", False)
    listen()
    _crash(script)
    supply.settled()
    assert not supply.on("CH1")


def test_a_confirmed_off_is_not_sent_again_when_its_client_crashes(supply):
    script = supply.connect()
    script.set_output("CH1", True)
    script.set_output("CH1", False)
    sent = supply.link.commands.count("OUTPut CH1,OFF")
    _crash(script)
    supply.settled()
    assert supply.link.commands.count("OUTPut CH1,OFF") == sent


def test_stopping_the_service_tries_again_what_could_not_be_switched_off(supply):
    script = supply.connect()
    script.set_output("CH1", True)
    supply.broken = True
    _crash(script)
    supply.settled()
    supply.broken = False
    supply.service.stop()
    assert not supply.on("CH1")


@pytest.mark.parametrize("how", ["with block", "exit"])
@pytest.mark.parametrize("trouble", ["none", "lost", "lost, and no way back"])
def test_a_failing_script_leaves_the_output_that_another_one_switched_on_since(supply, how, trouble):
    script, other = supply.connect(), supply.connect("other")
    script.set_output("CH1", True)
    script.set_output("CH2", True)
    other.set_output("CH1", False)
    other.set_output("CH1", True)
    if trouble != "none":
        _crash(script)
        wait_until(lambda: not supply.on("CH2"), timeout=5)
        other.regain_control()
    if trouble == "lost, and no way back":
        script._reopen = lambda: (_ for _ in ()).throw(DsoError("discovery failed"))
    if how == "exit":
        scpi_profile._switch_off_unclosed([script])
    else:
        with pytest.raises(KeyboardInterrupt), script:
            raise KeyboardInterrupt
    wait_until(lambda: not supply.on("CH2"), timeout=5)
    assert supply.on("CH1")
    other.close()


def test_an_on_that_never_left_does_not_take_over_the_output(supply):
    script, other = supply.connect(), supply.connect("other")
    script.set_output("CH1", True)
    script.set_output("CH2", True)
    other.set_output("CH2", False)          # takes the control away, not the responsibility for CH1
    assert supply.slot.idle_close()
    open_link = supply.slot._open_link
    supply.slot._open_link = lambda *_a: (_ for _ in ()).throw(DsoError("open failed"))
    with pytest.raises(DsoError, match="open failed"):
        other.set_output("CH1", True)
    other.close()
    supply.slot._open_link = open_link
    _crash(script)
    supply.settled()
    assert not supply.on("CH1")


def test_an_off_that_failed_is_tried_again_whoever_asked_for_it(supply):
    script, desk = supply.connect(keep_outputs_on=True), supply.connect("desk")
    script.set_output("CH1", True)
    listen = _ignore(supply, "OUTPut CH1,OFF")
    with pytest.raises(SafeStateError):
        desk.emergency_off()
    listen()
    desk.close()
    _crash(script)
    supply.settled()
    assert not supply.on("CH1")


def test_a_replaced_instrument_is_never_opened_again_for_an_old_client(supply):
    old = supply.connect()
    old.set_output("CH1", True)
    retired = supply.slot
    configs = [InstrumentConfig("spd1", "siglent-spd3303x", address=retired.config.address,
                                options=(("timeout_ms", 1700),))]
    _changes, closing = supply.service._publish_instruments(configs)
    supply.service._join_closing(closing)
    assert not supply.on("CH1"), "nobody can switch it off through the service any more"
    new = supply.connect()
    new.set_output("CH1", True)
    _crash(old)
    wait_until(lambda: len(supply.service._conns) == 1, timeout=5)
    time.sleep(0.3)
    assert supply.on("CH1") and retired._link is None
    new.close()


def test_a_restarted_service_does_not_let_preserved_switch_back_on(supply, make_service):
    script = supply.connect()
    script.set_output("CH1", True)
    with pytest.raises(DsoError, match="CH1"):
        with script.preserved():
            supply.service.stop()
            _service, endpoint = make_service(lambda _res, _ms: FakeTransport(), instruments=[supply.slot.config],
                                              open_fluke_link=supply._open)
            script._reopen = lambda: RemoteScpiTransport.connect(endpoint, "spd1", name="script")
            script.reconnect()
    assert not supply.on("CH1")
    script.close()


def test_a_failing_script_whose_off_did_nothing_does_not_count_as_closed_properly(supply):
    script = supply.connect()
    listen = None
    with pytest.raises(RuntimeError), script:
        script.set_output("CH1", True)
        listen = _ignore(supply, "OUTPut CH1,OFF")
        inner, tries = supply.link._handler, []

        def handler(cmd: str):
            if cmd == "OUTPut CH1,OFF":
                tries.append(cmd)
                if len(tries) == 5:             # past the four of the first attempt
                    listen()
                    return supply.link._handler(cmd)
            return inner(cmd)

        supply.link._handler = handler
        raise RuntimeError("boom")
    supply.settled()
    assert not supply.on("CH1")


def test_a_failing_script_switches_its_outputs_off_itself_behind_an_older_service(supply, monkeypatch):
    monkeypatch.setattr(server_module, "FEATURES", ["single_resend"])
    with pytest.raises(RuntimeError), supply.connect() as script:
        script.set_output("CH1", True)
        raise RuntimeError("boom")
    assert not supply.on("CH1")


# ---- safe state ------------------------------------------------------------------------------------

def test_emergency_off_gets_past_a_client_that_holds_the_supply(supply):
    script, desk = supply.connect(), supply.connect("desk")
    with script.transport.hold():
        script.set_output("CH1", True)
        results = desk.emergency_off()
        assert [(r.channel, r.outcome) for r in results] == [
            ("CH1", "confirmed"), ("CH2", "confirmed"), ("CH3", "unconfirmed")]
        assert not supply.on("CH1")
        with pytest.raises(Preempted):
            script.set_output("CH1", True)
    assert not supply.on("CH1")
    assert desk.output_state("CH1").on is False
    desk.close()


def test_emergency_off_does_not_end_a_client_that_is_only_reading(supply, monkeypatch):
    reader, desk = supply.connect("reader"), supply.connect("desk")
    reader.set_output("CH1", True)
    entered, release = threading.Event(), threading.Event()
    inner = supply.link._handler

    def slow(cmd: str):
        if cmd == "MEASure:VOLTage? CH1":
            entered.set()
            release.wait(10)
        return inner(cmd)

    supply.link._handler = slow
    readings = []
    reading = threading.Thread(target=lambda: readings.append(reader.read_output("CH1")))
    reading.start()
    assert entered.wait(5)
    stopping = threading.Thread(target=desk.emergency_off)
    stopping.start()
    release.set()
    stopping.join(15)
    reading.join(15)
    assert readings, "its reading went on"
    assert not supply.on("CH1")
    reader.read_output("CH1")
    reader.close()
    desk.close()


def test_emergency_off_reports_what_may_still_be_on(supply):
    desk = supply.connect("desk")
    desk.set_output("CH1", True)
    supply.broken = True
    with pytest.raises(SafeStateError, match="CH1"):
        desk.emergency_off()


def test_emergency_off_with_a_service_that_does_not_offer_it(supply, monkeypatch):
    monkeypatch.setattr(server_module, "FEATURES", ["single_resend"])
    desk = supply.connect("desk")
    desk.set_output("CH1", True)
    assert desk.emergency_off()[0].outcome == "confirmed"
    assert not supply.on("CH1")
    desk.close()


def test_an_interrupt_inside_preserved_leaves_the_outputs_off(supply):
    script = supply.connect()
    with pytest.raises(KeyboardInterrupt):
        with script.preserved():
            script.set_output("CH1", True)
            script.transport._remote._drop_socket()     # what a Ctrl+C during a request does to the connection
            raise KeyboardInterrupt
    assert not supply.on("CH1")
    script.close()


def test_switching_off_its_own_outputs_has_a_deadline(supply, monkeypatch):
    from metrideck.service import client

    script = supply.connect()
    script.set_output("CH1", True)
    release = threading.Event()
    inner = supply.link._handler
    supply.link._handler = lambda cmd: (release.wait(10) if "OFF" in cmd else None, inner(cmd))[1]
    monkeypatch.setattr(client, "_SAFE_STATE_DEADLINE_S", 0.2)
    monkeypatch.setattr(client, "_POLL_S", 0.02)
    with pytest.raises(DsoError, match="did not finish"):
        script.transport.switch_off_own()
    release.set()


def test_safe_state_does_not_end_a_reader_that_came_after_the_holder_it_looked_at(supply, monkeypatch):
    holder, reader, desk = supply.connect("holder"), supply.connect("reader"), supply.connect("desk")
    reading, release, readings = threading.Event(), threading.Event(), []
    inner = supply.link._handler

    def slow(cmd: str):
        if cmd == "SYSTem:STATus?" and not reading.is_set():
            reading.set()
            release.wait(10)
        return inner(cmd)

    supply.link._handler = slow
    revoke, lock = supply.slot.broker.revoke, holder.transport.hold()
    lock.__enter__()
    thread = threading.Thread(target=lambda: readings.append(reader.read_output("CH1")))

    def late(by, *args, **kwargs):          # the holder lets go and the reader starts just before the revoke
        if not reading.is_set():
            lock.__exit__(None, None, None)
            thread.start()
            assert reading.wait(5)
            threading.Timer(0.1, release.set).start()
        return revoke(by, *args, **kwargs)

    monkeypatch.setattr(supply.slot.broker, "revoke", late)
    desk.emergency_off()
    thread.join(10)
    assert readings, "its reading went on"
    for drv in (holder, reader, desk):
        drv.close()


@pytest.mark.parametrize("wrong", [{"endpoint": "tcp://127.0.0.1:6001"}, {"model": "owon-spe6103"}])
def test_a_client_never_reaches_another_supply_under_the_same_name(supply, monkeypatch, wrong):
    """The registry was changed and the running service has not taken it over."""
    monkeypatch.setattr("metrideck.service.launch.find_service", lambda *a, **k: supply.endpoint)
    script = supply.connect()
    script.set_output("CH1", True)
    here = {"endpoint": supply.slot.config.address, "model": supply.slot.config.model, **wrong}
    assert ScpiProfileDriver.emergency_off_through_service("spd1", **here) is None
    assert supply.on("CH1")
    with pytest.raises(DsoError, match="spd1.*registry"):
        ScpiProfileDriver.open(REGISTRY.get(here["model"]).profile, here["endpoint"], instrument_id="spd1")
    right = ScpiProfileDriver.emergency_off_through_service(
        "spd1", endpoint=supply.slot.config.address, model=supply.slot.config.model)
    assert right[0].outcome == "confirmed" and not supply.on("CH1")
    script.close()


def test_the_safe_command_goes_to_the_supply_in_the_registry_not_to_the_services_namesake(supply, monkeypatch):
    from metrideck.cli import main

    monkeypatch.setattr("metrideck.service.launch.find_service", lambda *a, **k: supply.endpoint)
    here = InstrumentConfig("spd1", supply.slot.config.model, address="tcp://127.0.0.1:6001")
    monkeypatch.setattr("metrideck.cli_scpi.registry.find_instrument", lambda name: here if name == "spd1" else None)
    asked = []

    def direct(ctx, target, *, address=None, fake=False):
        asked.append(address)
        return "spd1", make_fake_profile_driver(REGISTRY.get(here.model).profile)
    monkeypatch.setattr("metrideck.cli_scpi._open_scpi_driver", direct)
    script = supply.connect()
    script.set_output("CH1", True)
    res = CliRunner().invoke(main, ["psu", "safe", "spd1"])
    assert res.exit_code == 0, res.output
    assert asked == [here.endpoint]
    assert supply.on("CH1")                 # the other one is none of this command's business
    script.close()


def test_the_desks_safe_state_works_while_its_panel_waits_behind_another_program(supply, qtbot, monkeypatch):
    """The panel's own reading is queued behind the program that holds the supply: Safe State does not wait for it."""
    from metrideck.desk.scpi_panel import ScpiInstrumentPanel

    monkeypatch.setattr("metrideck.service.launch.find_service", lambda *a, **k: supply.endpoint)
    script = supply.connect()
    panel = ScpiInstrumentPanel(supply.slot.config)
    qtbot.addWidget(panel)
    panel.request_psu_read("CH1")
    qtbot.waitUntil(lambda: not panel.saves_pending(), timeout=10_000)
    with script.transport.hold():
        script.set_output("CH2", True)
        panel.request_psu_read("CH1")
        wait_until(lambda: supply.slot.broker.waiting, timeout=5)
        panel.safe_state_button.click()
        qtbot.waitUntil(lambda: not panel.saves_pending(), timeout=20_000)
    assert not supply.on("CH1") and not supply.on("CH2")
    assert [panel._psu_controls[ch]["state"].text() for ch in ("CH1", "CH2", "CH3")] == ["OFF", "OFF", "OFF sent"]
    qtbot.waitUntil(panel.shutdown, timeout=5000)


def test_the_desks_safe_state_works_before_its_panel_ever_got_through(supply, qtbot, monkeypatch):
    from metrideck.desk.scpi_panel import ScpiInstrumentPanel

    monkeypatch.setattr("metrideck.service.launch.find_service", lambda *a, **k: supply.endpoint)
    script = supply.connect()
    panel = ScpiInstrumentPanel(supply.slot.config)
    qtbot.addWidget(panel)
    with script.transport.hold():
        script.set_output("CH1", True)
        panel.safe_state_button.click()
        qtbot.waitUntil(lambda: not panel.saves_pending(), timeout=20_000)
        assert not supply.on("CH1")
    assert panel._psu_controls["CH1"]["state"].text() == "OFF"
    qtbot.waitUntil(panel.shutdown, timeout=5000)


def _desk_panel(supply, qtbot, monkeypatch):
    from metrideck.desk.scpi_panel import ScpiInstrumentPanel
    from metrideck.service import launch

    monkeypatch.setattr(launch, "find_service", lambda *_a, **_k: supply.endpoint)
    panel = ScpiInstrumentPanel(supply.slot.config)
    panel.heard = []
    panel.message.connect(panel.heard.append)
    qtbot.addWidget(panel)
    return panel


def _desk_settled(qtbot, panel) -> None:
    qtbot.waitUntil(lambda: not panel.saves_pending(), timeout=10_000)


def test_the_desk_and_a_script_share_a_supply_with_nothing_left_on(supply, qtbot, monkeypatch):
    panel, script = _desk_panel(supply, qtbot, monkeypatch), supply.connect()
    for box in ("v_spin", "i_spin"):
        panel._psu_controls["CH1"][box].setValue(0.4)
    panel.request_psu_apply("CH1")
    _desk_settled(qtbot, panel)
    script.set_output("CH1", True)                      # the Desk has let go
    panel.request_psu_output("CH2", True)
    _desk_settled(qtbot, panel)
    assert not supply.on("CH2") and any("script" in m for m in panel.heard)
    script.close()
    panel.shutdown()


def test_the_desks_safe_state_leaves_the_desk_in_charge(supply, qtbot, monkeypatch):
    panel = _desk_panel(supply, qtbot, monkeypatch)
    for _ in range(2):
        panel.request_psu_output("CH1", True)
        _desk_settled(qtbot, panel)
        assert supply.on("CH1"), panel.heard
        panel.request_safe_state()
        _desk_settled(qtbot, panel)
        assert not supply.on("CH1")
    panel.shutdown()


def test_the_desk_overrides_the_program_in_control(supply, qtbot, monkeypatch):
    panel, script = _desk_panel(supply, qtbot, monkeypatch), supply.connect()
    script.set_output("CH1", True)
    panel.override()
    _desk_settled(qtbot, panel)
    assert not supply.on("CH1")
    panel.request_psu_output("CH2", True)
    _desk_settled(qtbot, panel)
    assert supply.on("CH2"), panel.heard
    with pytest.raises(DsoError):
        script.set_output("CH1", True)
    script.close()
    panel.shutdown()


def test_the_desk_asks_the_program_in_control_to_let_go(supply, qtbot, monkeypatch):
    panel, script = _desk_panel(supply, qtbot, monkeypatch), supply.connect()
    script.set_output("CH1", True)
    panel.ask_release()
    _desk_settled(qtbot, panel)
    assert any("script" in m and "Override" in m for m in panel.heard), "it does not listen for that"
    assert supply.on("CH1")
    script.close()
    panel.shutdown()
