"""The Fluke 190 Series II through the meter layer and the model table (Task 3a).

What differs between a 190 and a 123 is decided by its profile, so what is tested here is that no rule of the
123 is applied to a 190: its models in `MODELS`, the acquisition HOLD (`HO`, IS bit 8, `AT`), a setup file that
records which meter of the family it came from, and a capture whose refusal stands instead of becoming the
123's "input B is off" fallback.

Nothing here touches a serial port, a real meter, the user's instrument registry or a real MetriDeck service:
the meters are `sim190.fake_link`, the registry is the empty one `tests/fluke/conftest.py` points every test
here at, and every service test runs a `ScopeService` of its own, in this process, on a simulated 190, and
stops it again. The slice that reaches the simulated slot from the command line (`METRIDECK_FAKE_FLUKE190`)
runs `metrideck` in this process against one of those services, with its desk config redirected too."""
from __future__ import annotations

import csv
import hashlib
import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner

from metrideck.cli import main as cli_main
from metrideck.datalog.sources import FlukeSource, capture_available
from metrideck.datalog.trend import save_trend_log
from metrideck.errors import FlukeRejected, Preempted, ProtocolError, ScopeTimeout, ServiceGone
from metrideck.instruments import registry
from metrideck.instruments.fluke import Fluke123, sim123
from metrideck.instruments.fluke import link as link_module
from metrideck.instruments.fluke import sim190
from metrideck.instruments.fluke.codec import parse_setup
from metrideck.instruments.fluke.link import SerialLink
from metrideck.instruments.fluke.profiles import PROFILE_190_II, PROFILE_190_II_2CH
from metrideck.instruments.fluke.scopemeter import HELD_MESSAGE, FlukeScopeMeter
from metrideck.instruments.fluke.sim190 import FakeFluke190Port, fake_link
from metrideck.instruments.models import MODELS
from metrideck.instruments.registry import HANTEK, InstrumentConfig, add_instrument, load_instruments, scan
from metrideck.waveform import Capture

FLUKE123 = MODELS["fluke123"]
# A method that falls over on a 123 rule instead of answering or refusing is what this file is for: a missing
# reading slot, an input the model does not have, a register it does not store.
_CRASHES = (KeyError, IndexError, AttributeError, TypeError, NameError, StopIteration)


def port_of(meter) -> FakeFluke190Port:
    """The simulated meter behind a link, as `test_f123` reaches its own."""
    return meter._link._port


def meter_for(model: str = "fluke190", **port_kwargs) -> FlukeScopeMeter:
    return FlukeScopeMeter(fake_link(model=model, **port_kwargs))


class SimClock:
    """Simulated time, as in `test_link.py`: a settle time passes at once."""

    def __init__(self):
        self.now = 1000.0

    def sleep(self, seconds):
        self.now += seconds

    def monotonic(self):
        return self.now


@pytest.fixture
def sim_time(monkeypatch):
    clock = SimClock()
    monkeypatch.setattr(time, "sleep", clock.sleep)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    return clock


# ---- the model table -----------------------------------------------------------------------------------

def test_models_describe_both_series_ii_shapes():
    four = MODELS["fluke190"]
    assert (four.id, four.display_name, four.connection) == ("fluke190", "Fluke 190 Series II", "serial")
    assert four.channels == ("A", "B", "C", "D")
    assert four.captures == frozenset({"normal", "trend"})         # no min/max record to ask for (p. 41)
    assert four.readings == ("R1", "R2", "R3", "R4")               # the four display slots (p. 29)
    assert four.actions == FLUKE123.actions | {"freeze"}           # the 123's, and HOLD
    assert (four.has_generator, four.decodable_setup, four.addable) == (False, False, False)

    two = MODELS["fluke190-2ch"]
    assert (two.id, two.display_name, two.connection) == ("fluke190-2ch", "Fluke 190 Series II (2 channels)",
                                                          "serial")
    assert two.channels == ("A", "B")
    assert two.readings == ("R1", "R2", "R3", "R4")                # all four slots verified live on Fluke 190-202
    assert two.captures == frozenset({"normal", "trend"})
    assert (two.has_generator, two.decodable_setup, two.addable) == (False, True, True)
    assert two.tested_firmware == "V11.46"


@pytest.mark.parametrize("model_id, profile", [("fluke190", PROFILE_190_II),
                                               ("fluke190-2ch", PROFILE_190_II_2CH)])
def test_a_190_model_agrees_with_the_profile_that_drives_it(model_id, profile):
    """`MODELS` and `profiles.PROFILES` say the same thing about the one meter, or a log, a panel and a
    capture disagree about what it has."""
    model = MODELS[model_id]
    assert (model.id, model.display_name) == (profile.model_id, profile.display_name)
    assert model.channels == profile.inputs
    assert model.readings == tuple(profile.reading_fields)
    assert model.captures == frozenset(
        {"normal"}
        | ({"minmax"} if profile.minmax_trace else set())
        | ({"trend"} if profile.trend_trace else set()))


@pytest.mark.parametrize("profile", [PROFILE_190_II, PROFILE_190_II_2CH])
def test_both_series_ii_profiles_have_a_hold_and_name_their_meter(profile):
    """Where the two rules of this slice come from: the HOLD of p. 21 and its IS bit 8 of p. 23, and the model
    field of the `ID` reply, which tells a `FLUKE 190-104` from a `Fluke-190-504` (p. 5) when the profile's own
    name covers both."""
    assert (profile.has_hold, profile.id_model_in_setup) == (True, True)
    assert profile.recall_holds is True                     # RS leaves it held (p. 48)
    assert profile.qs_registers is None                     # and a stored setup comes back only through RS
    expected_stamp = "start" if profile is PROFILE_190_II_2CH else "unknown"
    assert profile.trend_stamp == expected_stamp


def test_190_cannot_be_added_to_the_instrument_registry(tmp_path):
    """The untested 4-channel Series II stays non-addable; the bench-verified 2-channel Series II is addable."""
    path = tmp_path / "instruments.json"
    with pytest.raises(ValueError, match="choose from fluke123"):
        add_instrument("fluke190", "COM9", path=path)
    assert load_instruments(path) == [HANTEK]
    added = add_instrument("fluke190-2ch", "COM9", path=path)
    assert added == InstrumentConfig("fluke190-2ch", "fluke190-2ch", "COM9")
    assert load_instruments(path) == [HANTEK, added]


def test_a_scan_that_finds_a_190_reports_nothing():
    """An untested 4-ch 190 answering a scanned port is left alone, while a bench-verified 2-ch 190-202 is found."""
    four = FakeFluke190Port(channels=4)

    def open_four(name, baud, *, timeout, write_timeout):
        four.is_open, four.baudrate, four.timeout, four.write_timeout = True, baud, timeout, write_timeout
        return four

    assert scan(list_ports=lambda: ["COM9"], open_port=open_four) == []
    assert four.log[0] == "ID"

    two = FakeFluke190Port(channels=2)

    def open_two(name, baud, *, timeout, write_timeout):
        two.is_open, two.baudrate, two.timeout, two.write_timeout = True, baud, timeout, write_timeout
        return two

    found = scan(list_ports=lambda: ["COM9"], open_port=open_two)
    assert len(found) == 1 and found[0].model == "fluke190-2ch" and found[0].port == "COM9"


# ---- every public method on a 190 ----------------------------------------------------------------------

def _hold_a_turn(meter: FlukeScopeMeter) -> None:
    """`hold()` from one end to the other. On a port opened here there is nothing to take, and on the service
    one there is: both sides of the context manager run either way."""
    with meter.hold():
        pass


def _public_calls(meter: FlukeScopeMeter, tmp_path: Path) -> list[tuple[str, object]]:
    """Every public method of the meter layer, with the arguments a caller of this model would give it, except
    `power_off`: GD switches the simulated meter off, so nothing after it could be read. It runs last, on a
    meter of its own, below."""
    inputs = "".join(meter.profile.inputs)
    first_trend = next(iter(meter.profile.trend_trace))
    return [
        ("interface_version", meter.interface_version),
        ("status", meter.status),
        ("error_word", meter.error_word),
        ("reading", lambda: meter.reading("R1")),
        ("readings", meter.readings),
        ("reading_sources", meter.reading_sources),
        ("readings_with_sources", meter.readings_with_sources),
        ("trend_active", meter.trend_active),
        ("capture", lambda: meter.capture(inputs)),
        ("trend", lambda: meter.trend(first_trend)),
        ("screenshot", meter.screenshot),
        ("save_screenshot", lambda: meter.save_screenshot(tmp_path / "screen")),
        ("setup", meter.setup),
        ("setup of a register", lambda: meter.setup(1)),
        ("settings", meter.settings),
        ("save_setup", lambda: meter.save_setup(tmp_path / "setup")),
        ("load_setup", lambda: meter.load_setup(meter.save_setup(tmp_path / "setup2"))),
        ("freeze", meter.freeze),
        ("auto_set", meter.auto_set),
        ("default_setup", meter.default_setup),
        ("reset", meter.reset),
        ("arm", meter.arm),
        ("force_trigger", meter.force_trigger),
        ("clear_memory", meter.clear_memory),
        ("keypad", lambda: (meter.keypad(True), meter.keypad(False))),
        ("store_setup", lambda: meter.store_setup(2)),
        ("recall_setup", lambda: meter.recall_setup(2)),
        ("clock", meter.clock),
        ("sync_clock", meter.sync_clock),
        ("ask_release", meter.ask_release),
        ("override", meter.override),
        ("release", meter.release),
        ("abort", meter.abort),                 # nothing to cut on a port opened here; the service one has
        ("hold", lambda: _hold_a_turn(meter)),
    ]


def _refusals_of(model: str, calls, refused: dict[str, str]) -> None:
    """Run each named call, keeping the ones that refuse and failing on the ones that break."""
    for name, call in calls:
        try:
            call()
        except _CRASHES as e:
            pytest.fail(f"{model}.{name}() broke on a 190 instead of answering or refusing: "
                        f"{type(e).__name__}: {e}")
        except (FlukeRejected, ProtocolError, ValueError) as e:
            assert str(e).strip(), f"{model}.{name}() refused without saying why"
            refused[name] = str(e)


@pytest.mark.parametrize("model", ["fluke190", "fluke190-2ch"])
def test_every_method_runs_on_190_profile(model, tmp_path, sim_time):
    """Each public method answers, or refuses with a sentence that says why. None of them may break because
    the meter is not a 123: no missing reading slot, no input the model has no trace for, no register it
    never stores."""
    meter = meter_for(model)
    refused: dict[str, str] = {}
    _refusals_of(model, _public_calls(meter, tmp_path), refused)
    # `power_off` last and on a fresh fake, because it works by switching the meter off: this simulated Series
    # II has no `GD` on its table, so the meter's own explained refusal is what comes back.
    _refusals_of(model, [("power_off", meter_for(model).power_off)], refused)
    # The refusals the profile itself decides, each naming what is missing rather than an index.
    assert "reads only its present setup" in refused["setup of a register"]
    if model == "fluke190":
        assert "not yet supported" in refused["settings"]
        assert "TrendPlot is not on" in refused["trend"]
    else:
        assert "settings" not in refused                    # 2-ch 190-202 decodes its setup (setup_map_190)
        assert refused["trend"].startswith("Fluke")         # QW 11 refused with ack 2 while TrendPlot is off
    # `TA` and `GD` are the meter's own refusals, not ours: the 190 reference documents both for the family
    # (pp. 18, 55) and the simulator has them on none of its table, so the bench may well answer them.
    # Either way they answer or refuse in words. `CM` is refused by this program, not the meter: Plan 5
    # excludes clear-memory for a Series II (review I3), so it never reaches the wire at all.
    expected_meter_refusals = ("force_trigger", "power_off") if model == "fluke190" else ("power_off",)
    for name in expected_meter_refusals:
        assert refused[name].startswith("Fluke"), f"{name}: {refused[name]}"
    if model == "fluke190-2ch":
        assert "force_trigger" not in refused               # TA verified on Fluke 190-202
    assert "clear-memory" in refused["clear_memory"]
    expected = {"setup of a register", "trend", "clear_memory", "power_off"}
    if model == "fluke190":
        expected |= {"settings", "force_trigger"}
    assert set(refused) == expected


# ---- the acquisition HOLD ------------------------------------------------------------------------------

def test_hold_state_visible_and_cleared(sim_time):
    """`RS` leaves a Series II held and returns normally, `status()` says so, and `HO` and `AT` set and clear
    it (190 reference p. 21, p. 23 bit 8, p. 48)."""
    meter = meter_for("fluke190")
    assert meter.status().display_held is False

    meter.store_setup(3)
    meter.recall_setup(3)                       # p. 48: recalled, and held for analysis
    assert meter.status().display_held is True
    assert "Instrument in HOLD" in meter.status().flags

    meter.arm()                                 # AT: running again
    assert meter.status().display_held is False

    meter.freeze()                              # HO: held without recalling anything
    assert meter.status().display_held is True
    meter.arm()
    assert meter.status().display_held is False

    log = port_of(meter).log
    assert [line for line in log if line in ("SS 3", "RS 3", "AT", "HO")] == [
        "SS 3", "RS 3", "AT", "HO", "AT"]


def test_a_two_channel_series_ii_holds_the_same_way(sim_time):
    meter = meter_for("fluke190-2ch")
    meter.freeze()
    assert meter.status().display_held is True
    assert "HO" in port_of(meter).log


def test_a_123_is_never_held_and_cannot_be_frozen(sim_time):
    """A 123 has no `HO` and no name for IS bit 8: it is never shown as held even when its status word has
    that bit set, and freezing it is refused in words rather than by sending a command its manual does not
    have."""
    with Fluke123.open(None, fake=True) as meter:
        assert meter.status().display_held is False
        port = port_of(meter)
        port.replies["IS"] = b"13672\r"               # the recorded 123 word, plus bit 8 as a Series II sets it
        held = meter.status()
        assert held.word == 13672
        assert held.display_held is False             # the profile's `has_hold` decides, not the bit alone
        assert "Instrument in HOLD" not in held.flags  # and a 123's own words give that bit no name
        with pytest.raises(ProtocolError, match="Fluke 123 has no HOLD"):
            meter.freeze()
    assert "HO" not in port.log


def test_the_held_display_is_explained_once_for_every_layer():
    """The words the CLI, the panel and a log row all show while the meter is held (slices 3b and 3c)."""
    assert HELD_MESSAGE == "the meter display is held (frozen) — Arm or press HOLD/RUN to continue"


# ---- setup files ---------------------------------------------------------------------------------------

# Every Series II identity in this file is one of this program's own simulators' - `sim190._SHAPES`, or an
# `identity=` handed to `FakeFluke190Port` - never a recorded reply: no Series II has been read on hardware,
# so which spelling of its type number its `ID` reply carries is an assumption, as
# `profiles._series_190_ii_is` says. `Fluke-190-504` and `FLUKE 190-104` are simulated examples chosen only to
# be two different members of the family, which is all the check here needs.

def contents(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_a_190_setup_file_records_its_id_model(tmp_path):
    """The family's members differ, so a saved block carries the model field of the meter's own `ID` reply,
    which `model` and `firmware` cannot say. What is stored is exactly what the meter sent, first field
    verbatim."""
    with meter_for("fluke190") as meter:
        path = meter.save_setup(tmp_path / "bench")
    saved = contents(path)
    assert saved["id_model"] == "Fluke-190-504"          # this simulator's own identity, unchanged
    assert saved["model"] == "Fluke 190 Series II"
    assert saved["firmware"] == "V01.02"
    assert saved["settings"] == {}                       # no setup map for this family: nothing decoded


def test_a_190_setup_file_from_another_meter_of_the_family_is_refused(tmp_path, sim_time):
    """Same profile, same firmware, a different meter: the block is not sent. The two identities are simulated
    (see the note above); the point is that they differ in the model field and nowhere else."""
    with meter_for("fluke190") as meter:
        path = meter.save_setup(tmp_path / "bench")
    other = meter_for("fluke190", identity="FLUKE 190-104;V01.02;2016-05-01;English")
    assert other.firmware == "V01.02"                    # the firmware check alone would let it through
    with pytest.raises(ValueError, match="id_model"):
        other.load_setup(path)
    assert "PS" not in port_of(other).log


def test_a_190_setup_file_without_an_id_model_is_refused(tmp_path, sim_time):
    """A file that does not say which meter of the family it came from is not sent to one, and the same block
    with its field intact is."""
    with meter_for("fluke190") as meter:
        path = meter.save_setup(tmp_path / "bench")
        saved = contents(path)
        del saved["id_model"]
        nameless = tmp_path / "nameless.fluke-setup.json"
        nameless.write_text(json.dumps(saved), encoding="utf-8")

        with pytest.raises(ValueError, match="id_model"):
            meter.load_setup(nameless)
        assert "PS" not in port_of(meter).log

        meter.load_setup(path)                           # unchanged, it goes back
        assert "PS" in port_of(meter).log


def test_a_123_setup_file_needs_no_id_model_and_saves_nothing_extra(tmp_path, sim_time):
    """Plans 1-4's files stay loadable: a 123's `ID` field is its model name, so its files never carried
    `id_model` and still do not, and loading one is unchanged."""
    with Fluke123.open(None, fake=True) as meter:
        path = meter.save_setup(tmp_path / "bench")
        assert "id_model" not in contents(path)
        meter.load_setup(path)
        assert "PS" in port_of(meter).log


def test_a_190_is_asked_only_for_its_present_setup(sim_time):
    """`qs_registers=None`: a stored setup comes back only through `RS`, so asking for one is refused before
    anything is sent."""
    for model in ("fluke190", "fluke190-2ch"):
        meter = meter_for(model)
        with pytest.raises(ValueError, match="reads only its present setup"):
            meter.setup(4)
        assert port_of(meter).log == ["ID"]               # nothing sent, not even a QS


# ---- captures ------------------------------------------------------------------------------------------

def test_190_capture_error_surfaces_without_fallback(sim_time):
    """The 123's "input B is off, capture A alone" fallback is its profile's (`b_off_fallback`). A 190 whose
    input refuses has its refusal raised as it is, and no 123 setup decoding is done for it."""
    meter = meter_for("fluke190-2ch")
    port = port_of(meter)
    port.traces = (10, 11)                    # input B is off: its trace number is refused by the meter
    with pytest.raises(FlukeRejected) as e:
        capture_available(meter)
    assert e.value.command == "QW 20"
    assert "A and B are off" not in str(e.value)
    assert "QS" not in port.log                          # no 123 settings decoded to choose the inputs


def test_190_capture_takes_every_input_the_profile_has(sim_time):
    with meter_for("fluke190-2ch") as meter:
        capture, settings = capture_available(meter)
    assert sorted(capture.traces) == [1, 2]
    assert settings["Channel 1 label"] == "A" and settings["Channel 2 label"] == "B"


# ---- what the profile already decides (verified here, from Tasks 1-2) -----------------------------------

def test_190_readings_default_to_every_display_slot(sim_time):
    """A 190's slots all hold a reading, so `readings()` asks for all of them and never for a 123
    statistic that a Series II has none of."""
    for model, fields, modes in (
        ("fluke190", PROFILE_190_II, ("scope", "trend")),
        ("fluke190-2ch", PROFILE_190_II_2CH, ("scope", "trend_stopped")),
    ):
        for mode in modes:
            with meter_for(model, mode=mode) as meter:
                assert set(meter.readings()) == set(fields.reading_fields)
                assert "QS" not in port_of(meter).log    # no TrendPlot probe needed for a 190's readings


def test_190_trend_active_uses_its_own_probe(sim_time):
    with meter_for("fluke190") as meter:
        assert meter.trend_active() is False
        assert port_of(meter).log[-1] == "QW 11,S"       # the administration block, not QM 13
    with meter_for("fluke190", mode="trend") as meter:
        assert meter.trend_active() is True


# ---- through the service --------------------------------------------------------------------------------

FLUKE190 = InstrumentConfig("fluke190", "fluke190", "COM6")


@pytest.fixture
def service_with_held_190(monkeypatch):
    """A MetriDeck service of this test's own, in this process, with one simulated 190 slot left in HOLD. It
    publishes in the service folder `conftest.py` gives every test here, and is stopped again at teardown; a
    test that ever looked for a service of its own instead is refused, so none can start the user's. Its
    `opens` list says when the slot opened the serial port, which is only ever for a command."""
    from metrideck.fake import FakeTransport
    from metrideck.service import launch
    from metrideck.service.server import ScopeService

    def refuse_start(*args, **kwargs):
        raise AssertionError("a test tried to start a MetriDeck service of its own")

    monkeypatch.setattr(launch, "start_service", refuse_start)

    port = FakeFluke190Port(channels=4)
    port.in_hold = True                       # the meter on the bench was left frozen
    opens: list[str] = []

    def open_link(config: InstrumentConfig) -> SerialLink:
        opens.append(config.port)
        link = SerialLink(config.port, profile=PROFILE_190_II, open_port=lambda *a, **k: port)
        link.open()
        return link

    service = ScopeService(lambda resource, ms: FakeTransport(), instruments=[FLUKE190],
                           open_fluke_link=open_link, idle_s=None)
    service.start()
    try:
        yield service, port, opens
    finally:
        service.stop()


def test_connect_to_a_held_190_takes_no_lock_and_sends_nothing(service_with_held_190):
    """The slot's hello names the model, so connecting to a 190 asks the meter nothing, opens its port not at
    all and takes no lock: a meter frozen on the bench is connected to without disturbing it or waiting for
    it, and its held display is what the connection says."""
    service, port, opens = service_with_held_190
    meter = FlukeScopeMeter.connect(instrument="fluke190", name="3a", share=True)
    try:
        assert port.log == []                             # not even an ID to find out what it is
        assert opens == []                                # the port stays shut until a command runs
        assert service.status_v2()["instruments"]["fluke190"]["holder"] is None
        assert meter.profile is PROFILE_190_II            # the hello's model chose the profile
        assert meter.status().display_held is True        # and the frozen display is what it says
        assert opens == ["COM6"]                          # only this command opened it
    finally:
        meter.close()
    assert port.log == ["ID", "IS"]                       # what opening it and the one command both cost


# ---- the simulated slot on a fake service, and who can find it (slice 3b-i) -----------------------------

_FAKE190_ENV = "METRIDECK_FAKE_FLUKE190"
_TODAYS_INSTRUMENTS = {"hantek", "fluke123", "openlcr"}  # default fake service instruments without 190 slot


def no_meter_pauses(monkeypatch):
    """The pauses a real meter needs, switched off: the simulated one answers as soon as it is asked."""
    for name in ("_PAUSE_S", "_CHAR_GAP_S", "_SETTLE_S", "_STATUS_PAUSE_S"):
        monkeypatch.setattr(link_module, name, 0.0)
    monkeypatch.setattr(link_module, "_RETRY_PAUSES_S", (0.0, 0.0, 0.0))


@pytest.fixture
def fake_fluke_service(monkeypatch):
    """A fake MetriDeck service of this test's own, with the instrument arguments `metrideck service --fake`
    gives one (`service.app._instruments`), publishing its endpoint in the service folder `conftest.py` points
    every test here at. `make("1")` puts `METRIDECK_FAKE_FLUKE190` in the environment first and `make(None)`
    leaves it out; `extra=` adds slots the environment variable cannot describe, an id of its own beside the
    model it is served as. One runs at a time, because they all publish in that one folder. Each is stopped at
    teardown, and a test that looked for a service of its own instead is refused, so none can reach the user's.
    The desk config is redirected as well: `metrideck log` names a folder for its files."""
    from metrideck import config as desk_config
    from metrideck.fake import FakeTransport
    from metrideck.service import app as service_app
    from metrideck.service import launch
    from metrideck.service.endpoint import service_dir
    from metrideck.service.server import ScopeService

    def refuse_start(*args, **kwargs):
        raise AssertionError("a test tried to start a MetriDeck service of its own")

    monkeypatch.setattr(launch, "start_service", refuse_start)
    monkeypatch.setattr(registry, "_SERVICE_ANSWER_S", 60.0)    # (a machine that stands still is not a service without an answer)
    no_meter_pauses(monkeypatch)
    home = Path(os.environ["METRIDECK_INSTRUMENTS"]).parent
    monkeypatch.setenv("METRIDECK_DESK_CONFIG", str(home / "metrideck.json"))
    monkeypatch.setattr(desk_config, "documents_dir", lambda: home / "Documents")

    started: list = []

    def make(shape: str | None, extra: tuple[InstrumentConfig, ...] = (), *, mode: str = "scope") -> object:
        if shape is None:
            monkeypatch.delenv(_FAKE190_ENV, raising=False)
        else:
            monkeypatch.setenv(_FAKE190_ENV, shape)
        arguments = service_app._instruments(fake=True)
        if extra or mode != "scope":
            # a slot under an id of its own, which is what a service's instrument list can hold and the
            # registry never can: the 190 fake answers it because the fake is chosen by the slot's model.
            # `mode` is what that simulated Series II is doing: "trend" gives its TrendPlot traces a record
            # to download, which the slot's default "scope" mode has none of.
            arguments["instruments"] = [*arguments["instruments"], *extra]
            served = arguments["open_fluke_link"]
            arguments["open_fluke_link"] = lambda config: (
                fake_link(model=config.model, mode=mode) if config.model in ("fluke190", "fluke190-2ch")
                else served(config))
        service = ScopeService(lambda resource, ms: FakeTransport(), idle_s=None, endpoint_dir=service_dir(),
                               **arguments)
        service.start()
        started.append(service)
        return service

    try:
        yield make
    finally:
        for service in started:
            service.stop()


def run_cli(*args) -> object:
    """`metrideck`, in this process, against the service the test started."""
    return CliRunner().invoke(cli_main, list(args))


@pytest.mark.parametrize("shape, ident, profile", [("1", "fluke190", PROFILE_190_II),
                                                   ("4", "fluke190", PROFILE_190_II),
                                                   ("2", "fluke190-2ch", PROFILE_190_II_2CH)])
def test_a_fake_service_serves_the_190_shape_its_env_var_asks_for(fake_fluke_service, shape, ident, profile):
    """`METRIDECK_FAKE_FLUKE190` is the only way a 190 slot exists (the registry refuses the model): 1 or 4 is
    the four-channel Series II, 2 the two-channel one (ruling R5), and the slot's hello reply names it, so the
    meter layer is driven by that profile and nothing is asked of the meter to find out."""
    service = fake_fluke_service(shape)
    instruments = service.status_v2()["instruments"]
    assert set(instruments) == _TODAYS_INSTRUMENTS | {ident}
    assert instruments[ident]["model"] == ident
    meter = FlukeScopeMeter.connect(instrument=ident, name="3b-i", share=True)
    try:
        assert meter.profile is profile
        assert meter.readings() == {"R1": 1.0, "R2": 2.0, "R3": 3.0, "R4": 4.0}
    finally:
        meter.close()


def test_a_two_channel_fake_190_slot_captures_two_inputs(fake_fluke_service):
    """R5's smoke test at this layer: the `=2` slot is a meter with inputs A and B, so a capture of both has
    two traces and a capture of C is refused before anything is sent."""
    service = fake_fluke_service("2")
    assert service.status_v2()["instruments"]["fluke190-2ch"]["model"] == "fluke190-2ch"
    meter = FlukeScopeMeter.connect(instrument="fluke190-2ch", name="3b-i", share=True)
    try:
        captured, _ = meter.capture("AB")
        assert sorted(captured.traces) == [1, 2]
        with pytest.raises(ValueError, match='must be "A", "B" or "AB"'):
            meter.capture("C")
    finally:
        meter.close()


def test_a_fake_service_without_the_env_var_serves_exactly_todays_instruments(fake_fluke_service):
    """Nothing about the simulated scope and 123 changes for anyone who does not ask for a 190."""
    service = fake_fluke_service(None)
    assert set(service.status_v2()["instruments"]) == _TODAYS_INSTRUMENTS
    meter = Fluke123.connect(instrument="fluke123", name="3b-i", share=True)
    try:
        assert meter.identity.startswith("FLUKE 123")
    finally:
        meter.close()


def test_a_real_service_never_gets_a_simulated_190_slot(monkeypatch):
    """The switch belongs to `--fake` alone: a real service reads the registry, which keeps refusing the
    model, so no environment variable can put a simulated meter on the bench."""
    from metrideck.service import app as service_app

    monkeypatch.setenv(_FAKE190_ENV, "1")
    arguments = service_app._instruments(fake=False)
    assert "open_fluke_link" not in arguments
    assert [config.id for config in arguments["instruments"]] == ["hantek"]


def test_an_unknown_fake_190_shape_is_refused_before_the_service_starts(monkeypatch):
    """A value that names no simulated meter is a mistake in the command line, not a service with no meters."""
    from metrideck.service import app as service_app

    monkeypatch.setenv(_FAKE190_ENV, "3")
    with pytest.raises(ValueError, match=_FAKE190_ENV):
        service_app._instruments(fake=True)


def test_the_cli_finds_the_190_the_running_service_reports(fake_fluke_service):
    """`metrideck fluke -i fluke190 readings` on a fake service: the instrument is in no registry, so it
    is found in what the running v2 service reports, and its four display slots come back."""
    fake_fluke_service("1")
    result = run_cli("-i", "fluke190", "fluke", "readings")
    assert result.exit_code == 0, result.output
    assert dict(line.split() for line in result.stdout.splitlines() if line.strip()) == {
        "R1": "1", "R2": "2", "R3": "3", "R4": "4"}

    result = run_cli("--json", "-i", "fluke190", "fluke", "readings")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"R1": 1.0, "R2": 2.0, "R3": 3.0, "R4": 4.0}


def test_the_cli_still_refuses_a_190_no_service_reports(fake_fluke_service):
    """The service-reported instruments are the only addition: with the slot not there, `-i fluke190` is the
    same unknown instrument it was, and nothing is guessed or started."""
    fake_fluke_service(None)
    result = run_cli("-i", "fluke190", "fluke", "readings")
    assert result.exit_code == 2
    assert "no instrument named 'fluke190'" in result.stderr


def test_the_log_reads_a_reading_of_the_simulated_190(fake_fluke_service, tmp_path):
    """`metrideck log --read fluke190:R1 --rows 2`: the reading's instrument is resolved the same way, and
    the log writes its two rows with the meter's value in them."""
    fake_fluke_service("1")
    out = tmp_path / "logs"
    result = run_cli("log", "--read", "fluke190:R1", "--rows", "2", "--out", str(out))
    assert result.exit_code == 0, result.output
    csvs = list(out.glob("*.csv"))
    assert len(csvs) == 1, list(out.iterdir())
    rows = csvs[0].read_text(encoding="utf-8").splitlines()
    assert "fluke190.R1" in rows[0], rows[0]                      # the column is named by instrument and slot
    assert len(rows) == 3, rows                                   # the header, and the two rows
    assert [float(row.rsplit(",", 1)[1]) for row in rows[1:]] == [1.0, 1.0]


def test_the_simulated_190_never_reaches_the_instrument_registry(fake_fluke_service):
    """It is served, never saved: `addable` is False, and no entry point that finds it writes it either, so
    the instrument list a restart reads stays exactly what it was."""
    registry_file = Path(os.environ["METRIDECK_INSTRUMENTS"])
    add_instrument("fluke123", "COM6")
    before = registry_file.read_bytes()
    fake_fluke_service("1")
    assert run_cli("-i", "fluke190", "fluke", "readings").exit_code == 0
    assert run_cli("-i", "fluke190", "fluke", "status").exit_code == 0
    assert registry_file.read_bytes() == before
    assert [config.id for config in load_instruments()] == ["hantek", "fluke123"]


# ---- fix round 1: --port beside -i, readings checked against the resolved model, and --fake -------------------

def test_the_cli_takes_the_port_of_the_instrument_it_was_named(fake_fluke_service):
    """`--port` beside `-i` is a cross-check, and a service-reported instrument has a port too - in the
    service's report rather than the instrument list. It matches, so the command runs; a port that does not
    match the named instrument is the same contradiction it always was, said in both its words."""
    fake_fluke_service("1")
    result = run_cli("-i", "fluke190", "fluke", "--port", "fake190", "readings")
    assert result.exit_code == 0, result.output
    assert dict(line.split() for line in result.stdout.splitlines() if line.strip()) == {
        "R1": "1", "R2": "2", "R3": "3", "R4": "4"}

    result = run_cli("-i", "fluke190", "fluke", "--port", "FAKE", "readings")
    assert result.exit_code == 2
    assert "-i fluke190 is on FAKE190, but --port says FAKE" in result.stderr


def test_a_log_reading_is_checked_against_the_model_the_service_reports(fake_fluke_service, tmp_path):
    """A service slot's id need not spell its model. Its readings are then checked against the model the
    service says it is: not skipped because the instrument list does not name the id, and not guessed from
    how the id is spelled."""
    fake_fluke_service(None, extra=(InstrumentConfig("bench190", "fluke190", "FAKE190"),))
    out = tmp_path / "logs"
    result = run_cli("log", "--read", "bench190:R1", "--rows", "2", "--out", str(out))
    assert result.exit_code == 0, result.output
    rows = list(out.glob("*.csv"))[0].read_text(encoding="utf-8").splitlines()
    assert "bench190.R1" in rows[0], rows[0]
    assert [float(row.rsplit(",", 1)[1]) for row in rows[1:]] == [1.0, 1.0]

    refused = tmp_path / "refused"
    result = run_cli("log", "--read", "bench190:A.main", "--rows", "2", "--out", str(refused))
    assert result.exit_code == 2
    assert "'A.main' is not a reading of fluke190" in result.stderr
    assert not refused.exists()               # refused before the folder, let alone an instrument, was made


def test_a_log_asks_the_running_service_once_for_all_the_instruments_it_must_name(fake_fluke_service,
                                                                                 tmp_path, monkeypatch):
    """Readings of two instruments the instrument list does not name: one status snapshot of the service that
    is already running, not one per id."""
    fake_fluke_service("1", extra=(InstrumentConfig("bench190", "fluke190", "FAKE190B"),))
    asked: list = []
    resolve = registry.service_reported

    def counted(*args, **kwargs):
        asked.append(1)
        return resolve(*args, **kwargs)

    monkeypatch.setattr(registry, "service_reported", counted)
    result = run_cli("log", "--read", "fluke190:R1", "--read", "bench190:R2", "--rows", "1",
                     "--out", str(tmp_path / "logs"))
    assert result.exit_code == 0, result.output
    assert len(asked) == 1, asked


def test_a_fake_log_refuses_a_meter_it_only_simulates_as_a_123(fake_fluke_service, tmp_path):
    """`--fake` opens this program's own simulated meter, and that one is a 123: it has no R1 to log. The
    refusal is before any instrument is opened, and says how to reach the service's simulated 190 instead."""
    fake_fluke_service("1")
    out = tmp_path / "logs"
    result = run_cli("--fake", "log", "--read", "fluke190:R1", "--rows", "2", "--out", str(out))
    assert result.exit_code == 2
    assert "fluke190" in result.stderr and "--fake" in result.stderr
    assert not out.exists()

    ok = run_cli("--fake", "log", "--read", "fluke123:A.main", "--rows", "1", "--out", str(out))
    assert ok.exit_code == 0, ok.output       # the 123 that flag really does simulate, unchanged


# ---- the Fluke CLI follows the meter's inputs and HOLD (slice 3b-ii) ---------------------------------------

def csv_rows(path: Path) -> list[list[str]]:
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.reader(fh))


def test_the_cli_captures_all_four_inputs_of_the_simulated_190(fake_fluke_service, tmp_path):
    """The CLI part of the brief's `test_four_input_capture_roundtrip`: `fluke capture ABCD` on the
    four-channel slot downloads inputs A-D as channels 1-4, reports each by its letter, and writes a CSV
    with one column group per input."""
    fake_fluke_service("1")
    out, npz = tmp_path / "abcd.csv", tmp_path / "abcd.npz"
    result = run_cli("-i", "fluke190", "fluke", "capture", "ABCD", "--csv", str(out), "--npz", str(npz))
    assert result.exit_code == 0, result.output
    assert sorted(Capture.load(npz).traces) == [1, 2, 3, 4]      # inputs A-D, numbered in the profile's order
    assert csv_rows(out)[0] == ["A time_s", "A [V]", "B time_s", "B [V]",
                                "C time_s", "C [V]", "D time_s", "D [V]"]
    assert "captured A, B, C and D" in result.stdout
    assert all(f"  {letter}:" in result.stdout for letter in "ABCD")

    data = json.loads(run_cli("--json", "-i", "fluke190", "fluke", "capture", "abcd").stdout)
    assert list(data["channels"]) == ["A", "B", "C", "D"]        # lower case, and the JSON names them too


def test_a_root_capture_of_the_simulated_190_saves_four_inputs(fake_fluke_service, tmp_path):
    """The CLI part of the brief's `test_190_reachable_from_every_entry_point`: the root `capture` on
    `-i fluke190` takes every input the meter has, not the 123's two, and the npz holds all four."""
    fake_fluke_service("1")
    npz = tmp_path / "root.npz"
    result = run_cli("-i", "fluke190", "capture", "--npz", str(npz))
    assert result.exit_code == 0, result.output
    captured = Capture.load(npz)
    assert sorted(captured.traces) == [1, 2, 3, 4]
    assert "captured A, B, C and D" in result.stdout


def test_a_root_capture_that_cannot_be_written_keeps_the_file_it_was_to_replace(fake_fluke_service, tmp_path,
                                                                                monkeypatch):
    fake_fluke_service("1")
    npz = tmp_path / "root.npz"
    npz.write_bytes(b"an earlier capture")

    def full_disk(_self, path):
        with open(path, "wb") as file:
            file.write(b"PK")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Capture, "save", full_disk)
    assert run_cli("-i", "fluke190", "capture", "--npz", str(npz)).exit_code != 0
    assert npz.read_bytes() == b"an earlier capture"


def test_the_two_channel_190_captures_ab_and_refuses_c_before_any_meter(fake_fluke_service, tmp_path,
                                                                       monkeypatch):
    """R5 at the CLI: on the `=2` slot, a capture of AB works and one of C is refused in the arguments -
    naming the inputs that meter has - before a meter is opened, so no capture command can reach one."""
    from metrideck.instruments.fluke import sim190

    opened: list = []
    real = sim190.fake_link

    def watching(*args, **kwargs):                        # every simulated meter this service opens
        link = real(*args, **kwargs)
        opened.append(link._port)
        return link

    monkeypatch.setattr(sim190, "fake_link", watching)
    fake_fluke_service("2")

    refused = run_cli("-i", "fluke190-2ch", "fluke", "capture", "C")
    assert refused.exit_code == 2
    assert "'C'" in refused.stderr
    assert "its inputs are A, B" in refused.stderr       # the error body itself names this meter's inputs
    assert opened == []                                   # not one meter opened: nothing reached the wire

    out = tmp_path / "ab.csv"
    result = run_cli("-i", "fluke190-2ch", "fluke", "capture", "AB", "--csv", str(out))
    assert result.exit_code == 0, result.output
    assert csv_rows(out)[0] == ["A time_s", "A [V]", "B time_s", "B [V]"]
    assert [line for port in opened for line in port.log if line.startswith("QW")] == ["QW 10", "QW 20"]


def test_a_123_capture_still_refuses_an_input_it_does_not_have():
    """The 123's refusal of `capture C` is today's, word for word: the arguments follow the meter's model,
    and every meter the instrument list can hold - and `--fake` simulates - is a 123."""
    result = run_cli("--fake", "fluke", "capture", "C")
    assert result.exit_code == 2
    assert "'C' is not one of 'a', 'b', 'ab'." in result.stderr


def test_the_cli_says_when_the_meter_display_is_held(service_with_held_190, tmp_path):
    """The CLI part of the brief's `test_hold_state_visible_and_cleared`: while the Series II is frozen,
    its commands say `HELD_MESSAGE` once on stderr without changing what they print or return, and after
    `arm` (AT) they do not say it again. A 123 never reports a held display, so this belongs to the 190."""
    status = run_cli("-i", "fluke190", "fluke", "status")
    assert status.exit_code == 0, status.output
    assert status.stderr.count(HELD_MESSAGE) == 1         # said once, not once per status word
    assert "Instrument in HOLD" in status.stdout          # the status itself, on stdout as it was

    readings = run_cli("-i", "fluke190", "fluke", "readings")
    assert readings.exit_code == 0, readings.output
    assert readings.stderr.count(HELD_MESSAGE) == 1
    assert dict(line.split() for line in readings.stdout.splitlines() if line.strip()) == {
        "R1": "1", "R2": "2", "R3": "3", "R4": "4"}

    captured = run_cli("-i", "fluke190", "fluke", "capture", "A", "--csv", str(tmp_path / "held.csv"))
    assert captured.exit_code == 0, captured.output
    assert captured.stderr.count(HELD_MESSAGE) == 1

    assert run_cli("-i", "fluke190", "fluke", "arm").exit_code == 0
    after = run_cli("-i", "fluke190", "fluke", "status")
    assert after.exit_code == 0, after.output
    assert HELD_MESSAGE not in after.stderr
    assert "Instrument in HOLD" not in after.stdout


# ---- setup registers and the recall HOLD follow the meter (final review I2) ------------------------------

def test_setup_store_and_recall_use_the_190_register_range(fake_fluke_service):
    """I2: `setup store` and `setup recall` accept the registers the selected meter's profile has - 1 to 15
    for a Series II (`store_registers`, reference pp. 26, 48) - not the Fluke 123's 1 to 10, which the CLI
    imposed before it ever opened the meter. One past the end is still refused, at the 190's own range."""
    fake_fluke_service("1")
    store = run_cli("-i", "fluke190", "fluke", "setup", "store", "15")
    assert store.exit_code == 0, store.output
    assert "setup stored in register 15" in store.stdout
    recall = run_cli("-i", "fluke190", "fluke", "setup", "recall", "15")
    assert recall.exit_code == 0, recall.output
    assert "setup recalled from register 15" in recall.stdout
    for action in ("store", "recall"):
        over = run_cli("-i", "fluke190", "fluke", "setup", action, "16")
        assert over.exit_code == 2, action
        assert "Invalid value for 'N'" in over.stderr
        assert "1<=x<=15" in over.stderr


def test_a_190_recall_says_the_meter_is_held_after(fake_fluke_service):
    """I2: `RS` leaves a Series II held (p. 48) and the CLI now says so after a successful recall, the way
    its other commands say it while the display is held: `HELD_MESSAGE` once on stderr, stdout unchanged.
    A recall that never happened - an empty register's refusal - says nothing."""
    fake_fluke_service("1")
    assert run_cli("-i", "fluke190", "fluke", "setup", "store", "7").exit_code == 0
    recall = run_cli("-i", "fluke190", "fluke", "setup", "recall", "7")
    assert recall.exit_code == 0, recall.output
    assert recall.stderr.count(HELD_MESSAGE) == 1
    assert "setup recalled from register 7" in recall.stdout

    empty = run_cli("-i", "fluke190", "fluke", "setup", "recall", "12")        # never stored
    assert empty.exit_code == 2
    assert HELD_MESSAGE not in empty.stderr


def test_the_123_setup_register_refusal_is_unchanged_word_for_word():
    """I2's 123 half: the range comes from the selected profile, and a meter the command line does not name
    is still the Fluke 123 - its refusal of a register outside 1 to 10 is byte-identical to what it was
    at 68450d7, the `IntRange` it has always used being what answers."""
    result = run_cli("fluke", "--fake", "setup", "store", "11")
    assert result.exit_code == 2
    assert result.stderr == ("Usage: main fluke setup store [OPTIONS] N\n"
                             "Try 'main fluke setup store --help' for help.\n"
                             "\n"
                             "Error: Invalid value for 'N': 11 is not in the range 1<=x<=10.\n")


# ---- clear-memory cannot be reached on a Series II (final review I3) --------------------------------------

@pytest.mark.parametrize("model", ["fluke190", "fluke190-2ch"])
def test_clear_memory_is_refused_on_a_190_before_any_byte(model, sim_time):
    """I3: Plan 5 excludes `CM` from the Series II - on a real meter it would erase the setups, captured
    waveforms and saved screens its owner stored - so the meter layer refuses it by name for a profile
    without `has_clear_memory`, before any byte goes out. The simulated port hears only the `ID` of
    opening it: no `CM`, and nothing else."""
    meter = meter_for(model)
    with pytest.raises(ProtocolError, match="clear-memory"):
        meter.clear_memory()
    assert "CM" not in port_of(meter).log


def test_clear_memory_refuses_a_190_before_opening_it(fake_fluke_service, monkeypatch):
    """I3's CLI half: `clear-memory --yes` on a Series II is refused before a meter is opened at all - not
    one simulated port was asked for during the command - naming this model and the command it lacks."""
    opened = watching_links(monkeypatch)
    fake_fluke_service("1")
    result = run_cli("-i", "fluke190", "fluke", "clear-memory", "--yes")
    assert result.exit_code == 2
    assert "Fluke 190 Series II" in result.stderr
    assert "clear-memory" in result.stderr
    assert opened == []                               # nothing opened: so zero bytes, and zero `CM`


# ---- fix round 1 (review r0): measure/watch, --fake, advisory HOLD, unchanged 123 help ----------------------

def watching_links(monkeypatch, module=sim190) -> list:
    """Every simulated meter a service opened during the test: a spy on `sim190.fake_link` (or on
    `sim123.fake_link`) that must be patched before the service starts, because the service asks for the link
    factory when it builds."""
    opened: list = []
    real = module.fake_link

    def watching(*args, **kwargs):
        link = real(*args, **kwargs)
        opened.append(link._port)
        return link

    monkeypatch.setattr(module, "fake_link", watching)
    return opened


def test_measure_and_watch_on_a_190_point_at_its_reading_slots(fake_fluke_service, monkeypatch):
    """T3b-c: a Series II's readings are its display slots R1-R4, which no channel-and-item spelling can
    name, so `measure` and `watch` refuse on the arguments - before a meter is opened - and say where the
    slots are read: `fluke readings` once, `log --read` repeatedly. A 123 keeps its measure and watch."""
    opened = watching_links(monkeypatch)
    fake_fluke_service("1")

    for refused in (run_cli("-i", "fluke190", "measure", "C", "R1"),
                    run_cli("-i", "fluke190", "watch", "A", "main")):
        assert refused.exit_code == 2
        assert "R1" in refused.stderr and "R4" in refused.stderr
        assert "fluke readings" in refused.stderr and "log --read" in refused.stderr
    assert opened == []                                   # refused in the arguments: nothing reached a wire

    ok = run_cli("--fake", "-i", "fluke123", "measure", "A", "main")   # the 123's measure, unchanged
    assert ok.exit_code == 0, ok.output
    assert "A main" in ok.stdout


def test_fake_beside_a_named_190_is_refused_before_any_meter(fake_fluke_service, tmp_path):
    """`--fake` is this program's own simulated Fluke 123, so beside `-i fluke190` it is a contradiction,
    not a 190: refused before any meter opens, on the `fluke` group and on the root `capture` alike. The
    service's simulated 190 is reached by leaving `--fake` out."""
    fake_fluke_service("1")

    group = run_cli("-i", "fluke190", "fluke", "--fake", "capture", "C")
    assert group.exit_code == 2
    assert "--fake" in group.stderr and "Fluke 123" in group.stderr
    assert "leave --fake out" in group.stderr

    npz = tmp_path / "root.npz"
    root = run_cli("--fake", "-i", "fluke190", "capture", "--npz", str(npz))
    assert root.exit_code == 2
    assert "--fake" in root.stderr and "leave --fake out" in root.stderr
    assert not npz.exists()                               # no 123 capture saved under the 190's name

    out = tmp_path / "a.csv"
    ok = run_cli("--fake", "fluke", "capture", "A", "--csv", str(out))   # `--fake` alone, unchanged
    assert ok.exit_code == 0, ok.output
    assert out.exists()


def broken_first_status(monkeypatch) -> list:
    """The first `status()` of any meter raises, as a refused, garbled or silent status word does at the
    link; every later one answers as usual. Returns the list that counts the calls."""
    from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter

    real = FlukeScopeMeter.status
    asked: list = []

    def flaky(self):
        asked.append(True)
        if len(asked) == 1:
            raise ProtocolError("simulated: the status word did not answer")
        return real(self)

    monkeypatch.setattr(FlukeScopeMeter, "status", flaky)
    return asked


def test_a_190_that_cannot_answer_its_status_still_gives_its_readings(fake_fluke_service, monkeypatch):
    """The HOLD note is advisory: when the status read fails the command says nothing about HOLD and gets
    on with what it was asked - the readings, and the error handling of the readings themselves untouched."""
    fake_fluke_service("1")
    asked = broken_first_status(monkeypatch)              # the one status read this command makes

    result = run_cli("-i", "fluke190", "fluke", "readings")
    assert result.exit_code == 0, result.output
    assert len(asked) == 1
    assert HELD_MESSAGE not in result.stderr              # no HOLD claim from a status that failed
    assert dict(line.split() for line in result.stdout.splitlines() if line.strip()) == {
        "R1": "1", "R2": "2", "R3": "3", "R4": "4"}


def test_a_190_whose_hold_check_fails_still_captures(fake_fluke_service, monkeypatch, tmp_path):
    """Same for a capture: the HOLD check's status read is the one that fails, and the capture goes on,
    asks the meter its own questions, and saves its file."""
    fake_fluke_service("1")
    asked = broken_first_status(monkeypatch)              # the HOLD check; capture's own status is fine

    out = tmp_path / "a.csv"
    result = run_cli("-i", "fluke190", "fluke", "capture", "A", "--csv", str(out))
    assert result.exit_code == 0, result.output
    assert asked and HELD_MESSAGE not in result.stderr
    assert out.exists() and csv_rows(out)[0][:2] == ["A time_s", "A [V]"]


@pytest.mark.parametrize("lost", [ServiceGone("lost connection to the scope service: connection closed"),
                                  ScopeTimeout("the service did not answer in time"),
                                  Preempted("taken over")], ids=["gone", "timeout", "preempted"])
def test_a_hold_check_that_loses_the_connection_ends_the_command(fake_fluke_service, monkeypatch, lost):
    """Only a refused or garbled status word is advisory. A lost or timed-out connection, or a hold taken
    over, is the command's own failure: it is reported as such, not swallowed and replaced by whatever the
    next request on a dead connection says, and no readings are printed."""
    from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter

    fake_fluke_service("1")

    def gone(self):
        raise lost

    monkeypatch.setattr(FlukeScopeMeter, "status", gone)
    result = run_cli("-i", "fluke190", "fluke", "readings")
    assert result.exit_code != 0
    assert str(lost) in result.output
    assert "R1" not in result.stdout


CAPTURE_HELP = """Usage: main fluke capture [OPTIONS] [A|B|AB]

  Download the present trace of input A (default), B or both.

Options:
  --minmax    Download the min/max record (not while TrendPlot is on).
  --csv FILE  Save samples as CSV.
  --npz FILE  Save capture as NumPy .npz.
  --help      Show this message and exit.
"""

READINGS_HELP = """Usage: main fluke readings [OPTIONS] [NAMES]...

  The meter's displayed readings (-- where it has none).

  NAMES are A or B, a dot, and main, sub, max, avg, min, max_time, avg_time or
  min_time, for example A.main. The default is each input's main and sub
  reading, plus the statistics while TrendPlot is on.

Options:
  --help  Show this message and exit.
"""

TREND_DOWNLOAD_HELP = """Usage: main fluke trend download [OPTIONS] [A|B]

  Download the TrendPlot record of input A or B (--log AB takes both, as one
  log).

Options:
  --csv FILE       Save as CSV: time_s from the first pair, min and max (empty
                   where there is no value).
  --log A|B|AB     Save the recording as a log (a CSV, its JSON sidecar and its
                   journal): one row per sample time, both inputs side by side,
                   each with its own min and max.
  --out DIRECTORY  Where --log writes (default: the log folder, so the Library
                   lists it).
  --help           Show this message and exit.
"""


def completion(command_path, param_name, incomplete="") -> list[str]:
    """What the shell offers for a parameter's own type - what a `click.Choice` offered, and what these
    arguments must offer again now that their checking moved into callbacks."""
    command = cli_main.commands[command_path[0]]
    for part in command_path[1:]:
        command = command.commands[part]
    param = next(p for p in command.params if p.name == param_name)
    return [item.value for item in param.type.shell_complete(None, param, incomplete)]


def test_the_123_help_and_completion_of_the_changed_commands_are_unchanged(monkeypatch):
    """The 123's CLI is byte-identical, help and completion included: these three commands' help is the
    text it was at 58ff2f9, and their arguments still complete to the 123's A, B and AB."""
    monkeypatch.setenv("COLUMNS", "80")                   # the width Click wrapped the old help at
    for args, expected in ((["fluke", "capture"], CAPTURE_HELP),
                           (["fluke", "readings"], READINGS_HELP),
                           (["fluke", "trend", "download"], TREND_DOWNLOAD_HELP)):
        result = run_cli(*args, "--help")
        assert result.exit_code == 0
        assert result.output == expected, args

    assert completion(("fluke", "capture"), "inputs") == ["A", "B", "AB"]
    assert completion(("fluke", "trend", "download"), "channel") == ["A", "B"]
    assert completion(("fluke", "trend", "download"), "log_channels") == ["A", "B", "AB"]
    assert completion(("fluke", "capture"), "inputs", "a") == ["A", "AB"]   # filtered as a Choice filtered
    assert completion(("fluke", "capture"), "inputs", "b") == ["B"]


def test_a_190_input_error_names_the_inputs_it_has_or_the_combination_rule(fake_fluke_service):
    """Two different refusals: a letter this model has no input for, which says what it does have (the 2ch
    meter's story is tested beside its own slot); and a real letter spelled wrongly - twice, or out of
    order - which says inputs are given once each, in order."""
    fake_fluke_service("1")

    for wrong in ("BA", "AA", "BCA"):                     # real letters, spelled wrong
        combination = run_cli("-i", "fluke190", "fluke", "capture", wrong)
        assert combination.exit_code == 2, wrong
        assert "once" in combination.stderr and "order" in combination.stderr

    assert run_cli("-i", "fluke190", "fluke", "capture", "AC").exit_code == 0   # a subset, in order


# ---- logging and the TrendPlot export follow the meter (slice 3c) -----------------------------------------

FROZEN_NOTE = "display held: value may be frozen"      # the plan's words for a held Series II's logged value
TREND_HEADER_123 = ["time", "elapsed_s", "fluke123.A.min [V]", "fluke123.A.max [V]",
                    "fluke123.B.min [V]", "fluke123.B.max [V]"]


def trend_header_190(inputs: str, instrument: str = "fluke190") -> list[str]:
    """The export's columns for a Series II: the recording it has, which is a minimum and a maximum per
    step, each named by the instrument that made it. Its reading table has no statistic, so no statistic
    column is written - empty or otherwise."""
    return ["time", "elapsed_s", *[f"{instrument}.{letter}.{stat} [V]"
                                   for letter in inputs for stat in ("min", "max")]]


def setup_block_with(port: FakeFluke190Port, node_id: int, data: bytes) -> bytes:
    """The simulated Series II's setup block with one node's data replaced and its checksums fixed: the setup
    change a 190 log can only see as bytes, because no Series II setup node is decoded here."""
    out = bytearray(b"#0")
    for node in parse_setup(port.setup):
        payload = data if node.id == node_id else node.data
        out += bytes([0xA0 if node.last else 0x20, node.id]) + len(payload).to_bytes(2, "big")
        out += payload + bytes([sum(payload) & 0xff])
    return bytes(out) + b"\r"


def test_a_fluke_source_takes_its_units_from_the_profile_not_the_model_name():
    """The unit a log labels a Fluke column with is the profile's to state: a profile that names a unit for a
    reading gets it, whatever its model id, and one that names none claims none."""
    from dataclasses import replace
    from types import SimpleNamespace

    from metrideck.instruments.fluke.profiles import PROFILE_123

    stated = SimpleNamespace(profile=replace(PROFILE_190_II, reading_units={"R1": "V"}))
    assert FlukeSource(stated, "bench190").units(["R1", "R2"]) == {"R1": "V", "R2": None}
    unstated = SimpleNamespace(profile=replace(PROFILE_123, reading_units={}))
    assert FlukeSource(unstated, "fluke123").units(["A.max_time"]) == {"A.max_time": None}
    assert FlukeSource(SimpleNamespace(profile=PROFILE_123), "fluke123").units(
        ["A.main", "A.max_time", "B.avg_time", "B.min_time"]) == {
        "A.main": None, "A.max_time": "s", "B.avg_time": "s", "B.min_time": "s"}


def journal_events(path: Path) -> list[dict]:
    """What a log's journal holds, as the events the sidecar repeats."""
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_a_fluke_source_names_the_meter_it_was_given(sim_time):
    """A log's source says which meter it is, and what unit each reading has, from that meter's own profile
    rather than the 123's table. A Series II's readings are its display slots: their unit is what its `QM` slot
    table says, and a log reads its column units with no traffic at all (ruling L5), so no unit is claimed for
    them. A 123's model and units are what they always were, whatever id it is logged under."""
    for model in ("fluke190", "fluke190-2ch"):
        with meter_for(model) as meter:
            source = FlukeSource(meter, "bench190")
            assert source.model == model
            assert source.units(["R1", "R4"]) == {"R1": None, "R4": None}
            assert source.read(["R1", "R2"]) == {"R1": (1.0, None), "R2": (2.0, None)}

    with Fluke123(sim123.fake_link()) as meter:
        source = FlukeSource(meter, "fluke123-2")
        assert source.model == "fluke123"
        assert source.units(["A.main", "A.max_time"]) == {"A.main": None, "A.max_time": "s"}
        value, reason = source.read(["A.main"])["A.main"]
        assert value == pytest.approx(0.361) and reason is None


def test_a_190_log_source_reports_each_slot_s_input_and_unit(sim_time):
    """I5: a Series II log reads its display slots through the bracketed `readings_with_sources()`, so the log
    can say which input and unit each slot showed. The values and their reasons are exactly what they were; the
    source also hands the runner each slot's reported source and unit, for its journal."""
    for model in ("fluke190", "fluke190-2ch"):
        with meter_for(model) as meter:
            source = FlukeSource(meter, "bench190")
            port = port_of(meter)
            before = len(port.log)
            assert source.read(["R1", "R2"]) == {"R1": (1.0, None), "R2": (2.0, None)}
            assert source.slot_sources() == {"R1": ("A", "V"), "R2": ("B", "V")}
            # the bracketed acquisition, not the scalar one: the slot table, every slot value, the table again
            assert [line for line in port.log[before:] if line.startswith("QM")] == [
                "QM", "QM 11", "QM 21", "QM 31", "QM 41", "QM"]


def test_a_123_log_source_keeps_its_exact_commands_and_reports_no_slots(sim_time):
    """The 123 keeps exactly its present commands: a log read of one sends its scalar `QM <no>`, never the
    Series II's bracketed slot table, and it reports no slot sources for the runner to journal."""
    with Fluke123(sim123.fake_link()) as meter:
        source = FlukeSource(meter, "fluke123")
        port = port_of(meter)
        before = len(port.log)
        values = source.read(["A.main"])
        assert values["A.main"] == (pytest.approx(0.361), None)
        assert [line for line in port.log[before:] if line.startswith("QM")] == ["QM 11"]
        assert source.slot_sources() == {}


def test_190_log_snapshot_detects_setup_change(sim_time):
    """A Series II's setup is not decoded, so its log snapshot is the one thing that says whether it changed:
    the sha256 of the raw `QS` reply, with no decoded settings and no setup text beside it. A 123's snapshot
    carries its settings, its text and every raw node, exactly as it did."""
    with meter_for("fluke190") as meter:
        source = FlukeSource(meter, "fluke190")
        before = source.snapshot()
        assert before == {"setup sha256": hashlib.sha256(meter.setup().raw).hexdigest()}

        port = port_of(meter)
        port.setup = setup_block_with(port, 130, b"SCOPE 2.0V 100us")      # one byte, in a node nothing maps
        after = source.snapshot()
        assert list(after) == ["setup sha256"]
        assert after["setup sha256"] == hashlib.sha256(meter.setup().raw).hexdigest()
        assert after != before

    with meter_for("fluke190-2ch") as meter:
        snap = FlukeSource(meter, "fluke190-2ch").snapshot()
        assert snap["A range"] == "2 V/div" and snap["B range"] == "200 mV/div"
        assert "setup sha256" not in snap and "setup text" not in snap

    with Fluke123(sim123.fake_link()) as meter:
        snap = FlukeSource(meter, "fluke123").snapshot()
        assert snap["setup text"] and snap["A"] == "on" and snap["setup node 120"] == "0000"
        assert "setup sha256" not in snap


def test_190_trend_export_columns(tmp_path):
    """A Series II's TrendPlot is exported per input with the instrument id in front of every column: A to D
    on the four-channel meter and A/B only on the two-channel one (R5). The 123's pairs keep their
    `instrument.channel.min [unit]` columns, and its refusals keep their words."""
    with meter_for("fluke190", mode="trend") as meter:
        path = save_trend_log(meter, "ABCD", tmp_path)

    rows = csv_rows(path)
    assert rows[0] == trend_header_190("ABCD")
    assert len(rows) - 1 == 16                                  # four per-input grids, three filled steps and
                                                                # the one not filled each (review I4)
    assert all(len(row) == len(rows[0]) for row in rows)
    # the fake's steps are (-2,3,0.5), (-1,1,0.1), (-0.5,0.5,0) V and one it never filled
    assert [row[2] for row in rows[1:5]] == ["-2.0", "-1.0", "-0.5", ""]
    assert [row[3] for row in rows[1:5]] == ["3.0", "1.0", "0.5", ""]
    meta = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    assert list(meta["channels"]) == ["A", "B", "C", "D"]
    assert meta["instruments"]["fluke190"]["model"] == "fluke190"
    assert meta["stats"] == {}                                  # no statistic this profile provides

    two_ch = tmp_path / "2ch"
    with meter_for("fluke190-2ch", mode="trend_stopped") as meter:
        path = save_trend_log(meter, "R1R2R3R4", two_ch)
        assert csv_rows(path)[0] == trend_header_190(("R1", "R2", "R3", "R4"), instrument="fluke190-2ch")
        with pytest.raises(ValueError, match='channels must be "R1", "R2", "R3", "R4" or "R1R2R3R4", not'):
            save_trend_log(meter, "ABC", two_ch)                # only R1-R4 trend records on 2-ch 190-II

    with meter_for("fluke190", mode="trend") as meter:
        subset = tmp_path / "ac"
        path = save_trend_log(meter, "AC", subset)
    assert csv_rows(path)[0] == trend_header_190("AC")          # a subset, in the meter's order


def test_190_trend_export_times_are_relative_to_each_input(tmp_path):
    """Review I4: the 190 reference defines the record's time stamp (p. 67) but never says how it relates to
    the sample grid, so the export invents no absolute dates. Every input times from its own first step, the
    `time` column stays empty, the raw stamp is kept in the sidecar, and the sidecar says in one sentence
    why there are no absolute times."""
    told: list[str] = []
    with meter_for("fluke190", mode="trend") as meter:
        path = save_trend_log(meter, "ABCD", tmp_path, on_notice=told.append)

    rows = csv_rows(path)
    assert all(row[0] == "" for row in rows[1:])                # no absolute date column value invented
    grid = ["0.0", "0.0001", "0.0002", "0.0003"]                # the simulated record's own 100 us step,
    for group in range(4):                                      # each input: its own grid, starting at 0
        assert [row[1] for row in rows[1 + 4 * group:5 + 4 * group]] == grid
    filled = [f"{value:.1f}" for value in (-2.0, -1.0, -0.5)] + [""]   # three steps and the unfilled one
    for index, letter in enumerate("ABCD"):                     # each grid carries its own input's steps
        low, high = 2 + 2 * index, 3 + 2 * index
        own = rows[1 + 4 * index:5 + 4 * index]
        assert [row[low] for row in own] == filled
        assert [row[high] for row in own] == ["3.0", "1.0", "0.5", ""]
        others = rows[1:1 + 4 * index] + rows[5 + 4 * index:]   # and no other input's grid carries them
        assert all(row[low] == "" and row[high] == "" for row in others), letter

    meta = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    for letter in "ABCD":
        entry = meta["channels"][letter]
        assert entry["meter_start"] is None and entry["times"] == "relative"
        assert entry["meter_stamp"] == "2012-03-14T10:11:12"    # the raw stamp, kept as the meter said it
    assert "relative to each input's first step" in meta["time_note"]
    assert meta["time_source"] == "relative"                    # no clock is claimed for relative times
    assert len(told) == 1 and "relative to each input's first step" in told[0]
    assert "times are the meter's" not in told[0] and "computer's clock" not in told[0]


def test_a_123_trend_log_export_is_unchanged(monkeypatch, tmp_path):
    """The 123's TrendPlot log is byte for byte what it was: the same columns, the same statistic names and
    values in its sidecar, and its meter still named `fluke123` there. Only a Series II's export differs."""
    monkeypatch.setenv("METRIDECK_FLUKE_FAKE_MODE", "trend")
    result = run_cli("--fake", "fluke", "trend", "download", "--log", "AB", "--out", str(tmp_path))
    assert result.exit_code == 0, result.output

    csv_path = sorted(tmp_path.glob("*.csv"))[0]
    rows = csv_rows(csv_path)
    assert rows[0] == TREND_HEADER_123
    assert len(rows) - 1 >= 240
    meta = json.loads(csv_path.with_suffix(".json").read_text(encoding="utf-8"))
    assert meta["instruments"]["fluke123"]["model"] == "fluke123"
    assert list(meta["stats"]["A"]) == ["max", "avg", "min"]
    assert meta["stats"]["B"]["max"]["value"] == pytest.approx(4.947)

    # the 123's time column, pinned (review I4): its stamp-minus-steps rule stands, so every row keeps an
    # absolute time on one grid - the meter's own face (its recorded clock is decades from this computer's),
    # exactly `elapsed_s` after the first row's time, with no per-input relative grids anywhere
    assert meta["time_source"] == "meter" and "time_note" not in meta
    for letter in "AB":
        assert meta["channels"][letter]["meter_start"] is not None
        assert "times" not in meta["channels"][letter]
    first = datetime.fromisoformat(rows[1][0])
    assert all(row[0] for row in rows[1:])                      # every row has an absolute time
    assert [datetime.fromisoformat(row[0]) for row in rows[1:]] == [
        first + timedelta(seconds=float(row[1])) for row in rows[1:]]


def test_cli_trend_download_logs_the_simulated_190(fake_fluke_service, tmp_path):
    """`metrideck -i fluke190 fluke trend download --log ABCD` reaches the service's simulated Series II
    and exports it: the arguments follow its four inputs, and the log's columns name the slot it came from,
    instead of the command refusing through the 123's channel names."""
    fake_fluke_service("1", mode="trend")
    logs = tmp_path / "logs"

    result = run_cli("--json", "-i", "fluke190", "fluke", "trend", "download", "--log", "ABCD",
                     "--out", str(logs))
    assert result.exit_code == 0, result.output

    data = json.loads(result.stdout)
    assert data["channels"] == "ABCD"
    assert data["time_source"] == "relative"
    assert "relative to each input's first step" in data["time_note"]   # review I4: the CLI says the times
                                                                        # are relative, in JSON too
    csv_path = Path(data["log"])
    assert csv_rows(csv_path)[0] == trend_header_190("ABCD")
    assert json.loads(csv_path.with_suffix(".json").read_text(encoding="utf-8"))["instruments"] == {
        "fluke190": {"model": "fluke190", "identity": "Fluke-190-504;V01.02;2016-05-01;English",
                     "settings_at_start": {}}}


def test_the_service_190_slot_records_no_trend_by_default(fake_fluke_service, tmp_path):
    """What the export says when the simulated Series II has made no record: the service's 190 slot is built
    in its `scope` mode, so the command refuses the way it refuses on a meter whose TrendPlot is off, and the
    test fixture's `mode="trend"` is what gives the download above something to export."""
    fake_fluke_service("1")
    refused = run_cli("-i", "fluke190", "fluke", "trend", "download", "--log", "ABCD",
                      "--out", str(tmp_path / "refused"))
    assert refused.exit_code != 0
    assert "TrendPlot is not on" in refused.stderr
    assert not (tmp_path / "refused").exists()


def test_trend_stats_of_a_190_say_it_has_none(fake_fluke_service):
    """A Series II's reading table has no per-input statistics to read, so `trend stats` says that, and names
    the readings it does have, instead of refusing with the 123's statistic names."""
    fake_fluke_service("1", mode="trend")
    result = run_cli("-i", "fluke190", "fluke", "trend", "stats")
    assert result.exit_code != 0
    assert "no TrendPlot statistics" in result.stderr
    assert "R1, R2, R3 and R4" in result.stderr and "fluke readings" in result.stderr
    assert "unknown reading" not in result.stderr


def test_a_123_trend_stats_are_unchanged(fake_fluke_service, monkeypatch):
    """The same command on a 123 still answers its six statistics per input: the 190's refusal is not a rule
    that reached back into the 123's path."""
    fake_fluke_service("1")
    refused = run_cli("-i", "fluke123", "fluke", "trend", "stats")
    assert refused.exit_code != 0                               # the slot's 123 is not trend-recording
    assert "TrendPlot is not on" in refused.stderr

    monkeypatch.setenv("METRIDECK_FLUKE_FAKE_MODE", "trend")
    ok = run_cli("--fake", "fluke", "trend", "stats")
    assert ok.exit_code == 0, ok.output
    assert [line.split()[0] for line in ok.stdout.splitlines() if line.strip()] == [
        f"{channel}.{item}" for channel in "AB" for item in ("max", "avg", "min", "max_time", "avg_time",
                                                             "min_time")]
    assert all("--" not in line for line in ok.stdout.splitlines())


def test_a_held_190s_log_row_carries_the_frozen_note(fake_fluke_service, tmp_path):
    """The log-row part of the brief's `test_hold_state_visible_and_cleared`: while the Series II's display is
    held, every value the log records is recorded with the note that it may be a frozen one, and the value is
    still there. Once `arm` (AT) has run the meter again the note is gone."""
    service = fake_fluke_service("1")
    held_meter = FlukeScopeMeter.connect(instrument="fluke190", name="3c", share=True)
    try:
        held_meter.freeze()                         # HO: the meter on the bench is left frozen
    finally:
        held_meter.close()
    assert service.status_v2()["instruments"]["fluke190"]["holder"] is None
    assert HELD_MESSAGE in run_cli("-i", "fluke190", "fluke", "status").stderr

    held = tmp_path / "held"
    result = run_cli("log", "--read", "fluke190:R1", "--rows", "2", "--out", str(held))
    assert result.exit_code == 0, result.output
    rows = csv_rows(sorted(held.glob("*.csv"))[0])
    assert [float(row[-1]) for row in rows[1:]] == [1.0, 1.0]   # the value is recorded, held or not
    events = journal_events(sorted(held.glob("*.events.jsonl"))[0])
    notes = [event for event in events if event["kind"] == "error"]
    assert [event["reading"] for event in notes] == ["fluke190.R1", "fluke190.R1"]
    assert all(event["reason"] == FROZEN_NOTE for event in notes)
    sidecar = json.loads(sorted(held.glob("*.json"))[0].read_text(encoding="utf-8"))
    assert [event["reason"] for event in sidecar["recent"]["error"]] == [FROZEN_NOTE, FROZEN_NOTE]
    assert FROZEN_NOTE in result.stderr

    running = FlukeScopeMeter.connect(instrument="fluke190", name="3c", share=True)
    try:
        running.arm()                               # AT: running again, so nothing is frozen
    finally:
        running.close()
    armed = tmp_path / "armed"
    after = run_cli("log", "--read", "fluke190:R1", "--rows", "1", "--out", str(armed))
    assert after.exit_code == 0, after.output
    assert [float(row[-1]) for row in csv_rows(sorted(armed.glob("*.csv"))[0])[1:]] == [1.0]
    assert not [event for event in journal_events(sorted(armed.glob("*.events.jsonl"))[0])
                if event["kind"] == "error"]
    assert FROZEN_NOTE not in after.stderr


def test_a_190_whose_status_refuses_is_logged_without_a_note(fake_fluke_service, monkeypatch, tmp_path):
    """The frozen-value check is advisory, as the CLI's and the panel's are: a status word that is refused or
    garbled adds no note, and the row is logged as it was."""
    fake_fluke_service("1")
    asked = broken_first_status(monkeypatch)

    out = tmp_path / "logs"
    result = run_cli("log", "--read", "fluke190:R1", "--rows", "1", "--out", str(out))
    assert result.exit_code == 0, result.output
    assert len(asked) == 1
    assert [float(row[-1]) for row in csv_rows(sorted(out.glob("*.csv"))[0])[1:]] == [1.0]
    assert not [event for event in journal_events(sorted(out.glob("*.events.jsonl"))[0])
                if event["kind"] == "error"]
    assert FROZEN_NOTE not in result.stderr


def test_a_123_log_asks_its_meter_no_status_question(fake_fluke_service, monkeypatch, tmp_path):
    """A 123 has no acquisition HOLD to look for, so a log of one sends exactly the commands it always sent:
    the link's own one `IS`, then the setup and the reading of each row - never one status word per row."""
    opened = watching_links(monkeypatch, sim123)
    fake_fluke_service(None)

    out = tmp_path / "logs"
    result = run_cli("log", "--read", "fluke123:A.main", "--rows", "2", "--out", str(out))
    assert result.exit_code == 0, result.output
    assert [float(row[-1]) for row in csv_rows(sorted(out.glob("*.csv"))[0])[1:]] == [0.361, 0.361]
    assert opened, "the log never opened the simulated 123"
    assert [port.log for port in opened] == [["ID", "PC 19200", "IS",           # the service opening its slot
                                              "QS",                             # the startup snapshot
                                              "QS", "QM 11",                    # row 0
                                              "QS", "QM 11"]]                   # row 1
