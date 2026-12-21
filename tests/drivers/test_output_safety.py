"""Supplies and loads: an output counts as OFF only once the instrument itself has said so."""
from __future__ import annotations

import copy
import gc
import threading
import weakref

import pytest
import yaml

from metrideck.drivers import loader, scpi_profile
from metrideck.drivers.loader import DriverRegistry
from metrideck.drivers.protocols import SafeStateResult
from metrideck.drivers.scpi_profile import (ScpiProfileDriver, checked_safe_state_results, make_fake_profile_driver,
                                            parse_profile_dict)
from metrideck.errors import DsoError, SafeStateError, ScopeTimeout


def _registry() -> DriverRegistry:
    reg = DriverRegistry()
    reg.reload(include_user_profiles=False, include_entry_points=False)
    return reg


def _profile(model_id: str):
    return _registry().get(model_id).profile


class Bench:
    """A simulated instrument whose link can be made to fail: `fail(text, exc, times)` raises `exc` when a
    command containing `text` is sent, `ignore(text)` loses it (a relay that does not move)."""

    def __init__(self, model_id: str) -> None:
        self.drv: ScpiProfileDriver = make_fake_profile_driver(_profile(model_id))
        self._inner = self.drv.transport._handler
        self._faults: list[list] = []
        self._ignored: list[str] = []
        self._replies: dict[str, str] = {}
        self.drv.transport._handler = self._handle

    def _handle(self, cmd: str):
        for fault in self._faults:
            if fault[0] in cmd and fault[2] > 0:
                fault[2] -= 1
                raise fault[1]
        if any(text in cmd for text in self._ignored):
            return None
        for text, reply in self._replies.items():
            if text in cmd:
                return reply
        return self._inner(cmd)

    def fail(self, text: str, exc: BaseException | None = None, times: int = 10**6) -> None:
        self._faults.append([text, exc or DsoError("link down"), times])

    def ignore(self, text: str) -> None:
        self._ignored.append(text)

    def reply(self, text: str, reply: str) -> None:
        self._replies[text] = reply

    def heal(self) -> None:
        self._faults.clear()
        self._ignored.clear()
        self._replies.clear()

    @property
    def sent(self) -> list[str]:
        return self.drv.transport.commands

    def ch(self, name: str) -> dict:
        return self.drv._fake_state["channels"][name]

    @property
    def load(self) -> dict:
        return self.drv._fake_state


@pytest.fixture
def spd():
    return Bench("siglent-spd3303x")


@pytest.fixture
def sdl():
    return Bench("siglent-sdl1020x")


# ---- safe state ------------------------------------------------------------------------------------

def test_safe_state_reports_each_channel_and_what_could_not_be_confirmed(spd):
    for ch in ("CH1", "CH2", "CH3"):
        spd.ch(ch)["on"] = True

    results = spd.drv.safe_state()

    assert [(r.channel, r.outcome) for r in results] == [
        ("CH1", "confirmed"), ("CH2", "confirmed"), ("CH3", "unconfirmed")]     # CH3 has no status bit
    assert not any(spd.ch(ch)["on"] for ch in ("CH1", "CH2", "CH3"))


def test_safe_state_fails_when_the_output_still_reads_on(spd):
    spd.ch("CH1")["on"] = spd.ch("CH2")["on"] = True
    spd.ignore("OUTPut CH1,OFF")

    with pytest.raises(SafeStateError, match="CH1.*still.*ON") as caught:
        spd.drv.safe_state()

    assert [r.outcome for r in caught.value.results] == ["failed", "confirmed", "unconfirmed"]
    assert spd.ch("CH2")["on"] is False


def test_safe_state_fails_when_the_link_dies_before_the_readback(spd):
    spd.ch("CH1")["on"] = True
    spd.fail("SYSTem:STATus?", ScopeTimeout("no answer"))

    with pytest.raises(SafeStateError, match="CH1"):
        spd.drv.safe_state()

    assert spd.drv.output_state("CH1").on is None


def test_safe_state_sends_off_again_after_one_lost_command(spd):
    spd.ch("CH1")["on"] = True
    spd.fail("OUTPut CH1,OFF", times=1)

    assert spd.drv.safe_state()[0].outcome == "confirmed"
    assert spd.ch("CH1")["on"] is False


def test_safe_state_reconnects_when_the_link_is_lost(spd):
    spd.ch("CH1")["on"] = True
    good = spd.drv.transport
    dead = scpi_profile.FakeScpiTransport(lambda cmd: (_ for _ in ()).throw(DsoError("gone")))
    dead.lost = True
    spd.drv.transport = dead
    spd.drv._reopen = lambda: good

    assert spd.drv.safe_state()[0].outcome == "confirmed"
    assert spd.ch("CH1")["on"] is False
    assert dead.closed


def test_an_interrupt_during_safe_state_still_switches_every_channel_off(spd):
    for ch in ("CH1", "CH2", "CH3"):
        spd.ch(ch)["on"] = True
    spd.fail("OUTPut CH1,OFF", KeyboardInterrupt(), times=1)

    with pytest.raises(KeyboardInterrupt):
        spd.drv.safe_state()

    assert not any(spd.ch(ch)["on"] for ch in ("CH1", "CH2", "CH3"))


def test_load_safe_state_is_confirmed_by_the_load(sdl):
    sdl.load["load_on"] = True
    assert [(r.channel, r.outcome) for r in sdl.drv.safe_state()] == [("input", "confirmed")]
    sdl.load["load_on"] = True
    sdl.ignore(":INPut:STATe 0")
    with pytest.raises(SafeStateError, match="input"):
        sdl.drv.safe_state()


# ---- the state MetriDeck believes ------------------------------------------------------------------

def test_output_state_is_unknown_until_the_instrument_has_been_asked(spd):
    assert spd.drv.output_state("CH1").on is None
    assert spd.drv.output_state("CH1").confirmed_at is None

    spd.ch("CH1")["on"] = True
    spd.drv.read_output("CH1")

    assert spd.drv.output_state("CH1").on is True
    assert spd.drv.output_state("CH1").confirmed_at is not None


def test_the_state_is_learnt_even_when_the_measurement_fails(spd):
    spd.ch("CH1")["on"] = True
    spd.fail("MEASure:VOLTage?")

    with pytest.raises(DsoError):
        spd.drv.read_output("CH1")

    assert spd.drv.output_state("CH1").on is True


def test_a_failed_state_query_makes_the_state_unknown_and_keeps_when_it_was_last_confirmed(spd):
    spd.ch("CH1")["on"] = True
    spd.drv.read_output("CH1")
    confirmed_at = spd.drv.output_state("CH1").confirmed_at
    spd.fail("SYSTem:STATus?")

    with pytest.raises(DsoError):
        spd.drv.read_output("CH1")

    state = spd.drv.output_state("CH1")
    assert (state.on, state.last_on, state.confirmed_at) == (None, True, confirmed_at)


def test_switching_on_fails_when_the_output_reads_off(spd):
    spd.ignore("OUTPut CH1,ON")
    with pytest.raises(DsoError, match="CH1.*ON.*OFF"):
        spd.drv.set_output("CH1", True)
    assert spd.drv.output_state("CH1").on is False


def test_load_state_is_learnt_even_when_the_measurement_fails(sdl):
    sdl.load["load_on"] = True
    sdl.fail(":MEASure:VOLTage")
    with pytest.raises(DsoError):
        sdl.drv.read_input()
    assert sdl.drv.output_state("input").on is True


# ---- changing a live output ------------------------------------------------------------------------

def _setpoints(commands: list[str]) -> list[str]:
    return [c for c in commands if c.startswith(("CH1:VOLTage ", "CH1:CURRent ", "OUTPut CH1,"))]


@pytest.mark.parametrize(
    ("before", "after", "order"),
    [((3.3, 3.0), (12.0, 0.1), ["CH1:CURRent 0.1000", "CH1:VOLTage 12.0000"]),
     ((12.0, 0.1), (3.3, 3.0), ["CH1:VOLTage 3.3000", "CH1:CURRent 3.0000"])],
)
def test_a_live_supply_lowers_first_and_raises_second(spd, before, after, order):
    spd.ch("CH1").update(v_set=before[0], i_set=before[1], on=True)
    spd.drv.apply_output("CH1", volts=after[0], amps=after[1])
    assert _setpoints(spd.sent) == order


def test_a_live_supply_is_not_changed_when_its_present_settings_cannot_be_read(spd):
    spd.ch("CH1").update(v_set=3.3, i_set=3.0, on=True)
    spd.fail("CH1:VOLTage?")
    with pytest.raises(DsoError):
        spd.drv.apply_output("CH1", volts=12.0, amps=0.1)
    assert _setpoints(spd.sent) == []


def test_off_is_sent_even_when_the_new_settings_are_refused(spd):
    spd.ch("CH1")["on"] = True
    with pytest.raises(ValueError, match="exceeds"):
        spd.drv.apply_output("CH1", volts=40.0, on=False)
    assert spd.ch("CH1")["on"] is False


def test_an_output_is_not_switched_on_when_a_setting_fails(spd):
    spd.fail("CH1:CURRent ")
    with pytest.raises(DsoError):
        spd.drv.apply_output("CH1", volts=5.0, amps=0.5, on=True)
    assert "OUTPut CH1,ON" not in spd.sent


def test_a_current_limit_read_back_well_above_the_request_is_an_error(spd):
    spd.reply("CH1:CURRent?", "0.014")
    with pytest.raises(DsoError, match="readback"):
        spd.drv.set_current("CH1", 0.005)


def _load_writes(commands: list[str]) -> list[str]:
    return [c for c in commands if not c.endswith("?")]


def test_a_live_load_changes_mode_with_its_input_off(sdl):
    sdl.load["load_on"] = True
    sdl.drv.apply_input(mode="CR", level=100.0)
    assert _load_writes(sdl.sent) == [
        ":SOURce:INPut:STATe 0", ":SOURce:FUNCtion RESistance",
        ":SOURce:RESistance:LEVel:IMMediate 100.0000", ":SOURce:INPut:STATe 1"]


def test_a_live_load_changes_its_level_without_switching_off(sdl):
    sdl.load["load_on"] = True
    sdl.drv.apply_input(mode="CC", level=1.0)
    assert ":SOURce:INPut:STATe 0" not in sdl.sent
    assert sdl.load["load_levels"]["CC"] == 1.0


def test_a_load_stays_off_when_the_new_mode_cannot_be_set(sdl):
    sdl.load["load_on"] = True
    sdl.fail("RESistance:LEVel:IMMediate 100")
    with pytest.raises(DsoError, match="left OFF"):
        sdl.drv.apply_input(mode="CR", level=100.0)
    assert sdl.load["load_on"] is False


# ---- preserved() and leaving a `with` block --------------------------------------------------------

def test_preserved_does_not_switch_back_on_when_a_setting_was_not_restored(spd):
    spd.ch("CH1").update(v_set=3.3, i_set=0.5, on=True)
    with pytest.raises(DsoError, match="CH1.*left OFF"):
        with spd.drv.preserved():
            spd.drv.apply_output("CH1", volts=12.0)
            spd.fail("CH1:VOLTage 3.3")
    assert spd.ch("CH1")["on"] is False


def test_preserved_switches_back_on_when_everything_was_restored(spd):
    spd.ch("CH1").update(v_set=3.3, i_set=0.5, on=True)
    with spd.drv.preserved():
        spd.drv.apply_output("CH1", volts=12.0)
    assert spd.ch("CH1") == {"v_set": 3.3, "i_set": 0.5, "on": True}


def test_preserved_leaves_an_unreadable_output_alone_unless_the_body_switched_it_on(spd):
    spd.ch("CH3")["on"] = True
    with spd.drv.preserved():
        pass
    assert spd.ch("CH3")["on"] is True

    spd.ch("CH3")["on"] = False
    with spd.drv.preserved():
        spd.drv.set_output("CH3", True)
    assert spd.ch("CH3")["on"] is False


def test_preserved_leaves_the_settings_of_an_output_that_did_not_go_off(spd):
    spd.ch("CH1").update(v_set=12.0, i_set=0.1)
    sent = None
    with pytest.raises(DsoError, match="CH1.*left as they are"):
        with spd.drv.preserved():
            spd.drv.apply_output("CH1", volts=1.0, amps=3.0, on=True)
            spd.drv.apply_output("CH2", volts=1.0)
            spd.ignore("OUTPut CH1,OFF")
            sent = len(spd.sent)
    assert not [c for c in spd.sent[sent:] if c.startswith(("CH1:VOLTage ", "CH1:CURRent "))]
    assert [c for c in spd.sent[sent:] if c.startswith("CH2:VOLTage ")], "CH2 is off, so it is restored"


def test_preserved_leaves_the_settings_after_an_exception_too(spd):
    spd.ch("CH1").update(v_set=12.0, i_set=0.1)
    with pytest.raises(RuntimeError, match="boom"):
        with spd.drv.preserved():
            spd.drv.apply_output("CH1", volts=1.0, amps=3.0, on=True)
            spd.ignore("OUTPut CH1,OFF")
            raise RuntimeError("boom")
    assert (spd.ch("CH1")["v_set"], spd.ch("CH1")["i_set"]) == (1.0, 3.0)


def test_preserved_does_not_change_the_mode_of_a_load_that_did_not_go_off(sdl):
    with pytest.raises(DsoError, match="left as they are"):
        with sdl.drv.preserved():
            sdl.drv.apply_input(mode="CV", level=5.0, on=True)
            sdl.ignore(":INPut:STATe 0")
            sent = len(sdl.sent)
    assert not [c for c in sdl.sent[sent:] if "FUNCtion " in c or "IMMediate " in c]


def test_an_exception_in_a_with_block_switches_off_what_the_block_switched_on(spd):
    spd.ch("CH2")["on"] = True
    with pytest.raises(RuntimeError, match="boom"):
        with spd.drv as drv:
            drv.set_output("CH1", True)
            raise RuntimeError("boom")
    assert spd.ch("CH1")["on"] is False
    assert spd.ch("CH2")["on"] is True, "somebody else's output"


def test_keep_outputs_on_opts_out(spd):
    spd.drv.keep_outputs_on = True
    with pytest.raises(RuntimeError):
        with spd.drv as drv:
            drv.set_output("CH1", True)
            raise RuntimeError("boom")
    assert spd.ch("CH1")["on"] is True


def test_a_with_block_that_ends_normally_leaves_its_outputs_on(spd):
    with spd.drv as drv:
        drv.set_output("CH1", True)
    assert spd.ch("CH1")["on"] is True


def test_outputs_left_on_by_a_script_that_never_closed_are_switched_off_at_exit(spd):
    spd.drv.set_output("CH1", True)
    scpi_profile._switch_off_unclosed([spd.drv])
    assert spd.ch("CH1")["on"] is False


def test_on_is_not_sent_twice(spd):
    """The second one could undo an OFF that somebody else sent in between."""
    spd.ignore("OUTPut CH1,ON")
    with pytest.raises(DsoError, match="it reads OFF"):
        spd.drv.set_output("CH1", True)
    assert spd.sent.count("OUTPut CH1,ON") == 1


def test_a_slow_relay_is_read_again(spd):
    inner, reads = spd._inner, []

    def slow(cmd: str):
        if cmd == "SYSTem:STATus?":
            reads.append(cmd)
            if len(reads) == 1:
                return "0x0000"
        return inner(cmd)

    spd._inner = slow
    spd.drv.set_output("CH1", True)
    assert spd.drv.output_state("CH1").on is True


def test_the_state_says_it_may_be_on_until_the_instrument_answers(spd):
    spd.drv.set_output("CH1", False)
    spd.fail("SYSTem:STATus?")
    with pytest.raises(DsoError):
        spd.drv.set_output("CH1", True)
    assert spd.drv.output_state("CH1").may_be_on
    spd.heal()
    spd.drv.set_output("CH1", False)
    assert not spd.drv.output_state("CH1").may_be_on


def test_a_driver_that_nobody_holds_any_more_is_still_switched_off_at_exit(monkeypatch):
    """`def power_up(): open_instrument(...).set_output("CH1", True)`: the driver is gone before the exit."""
    inner = make_fake_profile_driver(_profile("siglent-spd3303x"))
    link, state = inner.transport, inner._fake_state
    monkeypatch.setattr(ScpiProfileDriver, "_open_link", staticmethod(lambda *a, **k: link))

    def power_up() -> None:
        drv = ScpiProfileDriver.open(_profile("siglent-spd3303x"), "tcp://127.0.0.1:1")
        drv._sleep = lambda _s: None
        drv.set_output("CH1", True)

    power_up()
    gc.collect()
    scpi_profile._at_exit()
    assert state["channels"]["CH1"]["on"] is False


def test_a_forgotten_meter_still_closes_its_port(monkeypatch):
    """Only a driver that has an output to switch off is kept."""
    inner = make_fake_profile_driver(_profile("siglent-spd3303x"))
    monkeypatch.setattr(ScpiProfileDriver, "_open_link", staticmethod(lambda *a, **k: inner.transport))
    drv = ScpiProfileDriver.open(_profile("siglent-spd3303x"), "tcp://127.0.0.1:1")
    drv._sleep = lambda _s: None
    drv.read_output("CH1")
    gone = weakref.ref(drv)
    del drv
    gc.collect()
    assert gone() is None


def test_a_driver_made_from_a_transport_is_switched_off_at_exit_too():
    sim = make_fake_profile_driver(_profile("siglent-spd3303x"))

    def power_up() -> None:
        ScpiProfileDriver(sim.profile, sim.transport, sleep=lambda _s: None).set_output("CH1", True)

    power_up()
    gc.collect()
    scpi_profile._at_exit()
    assert sim._fake_state["channels"]["CH1"]["on"] is False


# ---- operations and safe state in several threads -----------------------------------------------------

def _hold(bench: Bench, text: str) -> tuple[threading.Event, threading.Event]:
    """The next command containing `text` waits: `(entered, release)`."""
    entered, release, inner = threading.Event(), threading.Event(), bench._inner

    def handler(cmd: str):
        if text in cmd and not entered.is_set():
            entered.set()
            assert release.wait(10)
        return inner(cmd)

    bench._inner = handler
    return entered, release


def test_a_safe_state_cuts_the_operation_in_progress_short(spd):
    entered, release = _hold(spd, "CH1:VOLTage 4")
    errors = []

    def apply() -> None:
        try:
            spd.drv.apply_output("CH1", volts=4.0, amps=0.3, on=True)
        except DsoError as e:
            errors.append(str(e))

    working = threading.Thread(target=apply)
    working.start()
    assert entered.wait(5)
    stopping = threading.Thread(target=spd.drv.safe_state)
    stopping.start()
    while not spd.drv._stops_waiting:
        pass
    release.set()
    working.join(10)
    stopping.join(10)
    assert errors and "safe state" in errors[0]
    assert "OUTPut CH1,ON" not in spd.sent and "CH1:CURRent 0.3000" not in spd.sent
    assert spd.drv.output_state("CH1").on is False


def test_commands_of_two_threads_do_not_mix(spd):
    entered, release = _hold(spd, "CH1:VOLTage 4")
    threads = [threading.Thread(target=spd.drv.apply_output, args=(ch,), kwargs={"volts": 4.0, "amps": 0.3})
               for ch in ("CH1", "CH2")]
    threads[0].start()
    assert entered.wait(5)
    threads[1].start()
    threads[1].join(0.2)
    release.set()
    for thread in threads:
        thread.join(10)
    chans = [c[:3] for c in spd.sent if c.startswith("CH")]
    assert chans == sorted(chans)


def test_a_safe_state_inside_preserved_is_not_undone(spd):
    spd.ch("CH1").update(v_set=3.3, i_set=0.5, on=True)
    with pytest.raises(DsoError, match="not switched on"):
        with spd.drv.preserved():
            spd.drv.safe_state()
    assert spd.ch("CH1")["on"] is False


def test_preserved_does_not_switch_on_over_a_new_connection(spd):
    spd.ch("CH1").update(v_set=3.3, i_set=0.5, on=True)
    link = spd.drv.transport
    spd.drv._reopen = lambda: link
    with pytest.raises(DsoError, match="CH1.*opened again"):
        with spd.drv.preserved():
            spd.drv.reconnect()
    assert spd.ch("CH1")["on"] is False


def test_a_failed_off_leaves_the_output_may_be_on_even_if_it_was_never_read(spd):
    spd.fail("OUTPut CH1,OFF")
    with pytest.raises(DsoError):
        spd.drv.set_output("CH1", False)
    assert spd.drv.output_state("CH1").may_be_on


# ---- results ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize(("outcomes", "worst"), [(("failed", "confirmed"), "failed"),
                                                 (("unconfirmed", "confirmed"), "unconfirmed"),
                                                 (("off!", "confirmed"), "failed")])
def test_of_two_results_for_one_output_the_worse_counts(outcomes, worst, order):
    results = [SafeStateResult("CH1", outcome) for outcome in outcomes[::order]]
    assert [r.outcome for r in checked_safe_state_results(results, ["CH1"])] == [worst]


# ---- profiles --------------------------------------------------------------------------------------

def test_a_supply_without_channels_has_one_called_ch1():
    raw = _raw("owon_spe6103")
    raw.pop("channels", None)
    drv = make_fake_profile_driver(parse_profile_dict(raw))
    assert drv.channels == ("CH1",)
    with pytest.raises(ValueError, match="CH2"):
        drv.set_voltage("CH2", 85.0)
    with pytest.raises(ValueError, match="exceeds"):
        drv.set_voltage("CH1", 85.0)


def _unreportable():
    raw = _raw("owon_spe6103")
    del raw["commands"]["set_output"]["query"]
    return make_fake_profile_driver(parse_profile_dict(raw))


def test_preserved_leaves_the_settings_of_an_output_that_may_be_on_and_cannot_say_so():
    drv = _unreportable()
    state = drv._fake_state["channels"]["CH1"]
    state["on"] = True
    with drv.preserved():
        pass
    with pytest.raises(DsoError, match="CH1.*settings were left as they are"):
        with drv.preserved():
            drv.set_voltage("CH1", 1.0)
    assert state["on"] and state["v_set"] == 1.0


def test_preserved_restores_an_unreportable_output_that_it_has_switched_off():
    drv = _unreportable()
    with drv.preserved():
        drv.apply_output("CH1", volts=1.0, on=True)
    state = drv._fake_state["channels"]["CH1"]
    assert (state["on"], state["v_set"]) == (False, 5.0)


def _raw(name: str) -> dict:
    return yaml.safe_load((loader._BUNDLED_PROFILES_DIR / f"{name}.yaml").read_text(encoding="utf-8"))


def _without(data: dict, *path: str) -> dict:
    data = copy.deepcopy(data)
    here = data
    for key in path[:-1]:
        here = here[key]
    del here[path[-1]]
    return data


def _with(data: dict, value, *path: str) -> dict:
    data = copy.deepcopy(data)
    here = data
    for key in path[:-1]:
        here = here[key]
    here[path[-1]] = value
    return data


@pytest.mark.parametrize(
    ("data", "why"),
    [
        (_without(_raw("siglent_spd3303x"), "commands", "set_output"), "set_output"),
        (_without(_raw("siglent_sdl1020x"), "commands", "set_input"), "set_input"),
        (_with(_raw("siglent_spd3303x"), "OUTPut {ch},ON", "commands", "set_output", "write"), "on_off"),
        (_with(_raw("siglent_spd3303x"), "OUTPut {on_off}", "commands", "set_output", "write"), "ch"),
        (_with(_raw("siglent_spd3303x"), {"outputs": True}, "safe_state"), "off"),
        (_with(_raw("siglent_spd3303x"), {"output": False}, "safe_state"), "output"),
        (_with(_raw("siglent_sdl1020x"), {"input": "on"}, "safe_state"), "off"),
        (_with(_raw("siglent_spd3303x"), {"vmax": 32.0}, "limits", "CH1"), "vmax"),
        (_with(_raw("siglent_spd3303x"), {"v_max": 32.0}, "limits", "CH9"), "CH9"),
        (_with(_raw("siglent_sdl1020x"), {"i_max": 3.0}, "limits", "CC"), "i_max"),
        (_with(_raw("siglent_spd3303x"), "CH1", "channels"), "channels must be a list"),
        (_with(_raw("siglent_spd3303x"), "CH3", "switch_only_channels"), "switch_only_channels must be a list"),
        (_with(_raw("siglent_spd3303x"), ["CH1", "CH1"], "channels"), "named twice"),
        (_with(_raw("siglent_spd3303x"), {"query": "OUTPut? CH1"}, "commands", "read_output_state"), "same state query"),
        (_with(_raw("siglent_spd3303x"), {"query": "SYSTem:STATus?", "bitmask": {"CH1": 4, "CH2": 4}},
               "commands", "read_output_state"), "same state query"),
    ],
)
def test_unsafe_supply_and_load_profiles_are_rejected(data, why):
    with pytest.raises(ValueError, match=why):
        parse_profile_dict(data)


def test_lowercase_load_limits_are_enforced():
    raw = _raw("siglent_sdl1020x")
    raw["limits"] = {"cc": {"max": 1.0}, "cv": {"max": 1.0}, "cr": {"max": 1.0}, "cp": {"max": 1.0}}
    drv = make_fake_profile_driver(parse_profile_dict(raw))
    with pytest.raises(ValueError, match="exceeds"):
        drv.set_level(5.0, mode="CC")


def test_the_unmeasured_channel_can_be_switched_but_not_set_or_read(spd):
    spd.drv.set_output("CH3", True)
    assert spd.ch("CH3")["on"] is True
    assert "CH3" not in spd.drv.channels
    with pytest.raises(ValueError, match="CH3"):
        spd.drv.set_voltage("CH3", 1.0)
