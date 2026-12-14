"""The Fluke 199C as an instrument: its model description, the registry's and the scan's way of adding it, the
service's link to it, and the simulated slot a fake service gives it (Task 4).

Nothing here touches a serial port, a real meter, the user's instrument registry or a real MetriDeck service:
the meters are `sim199c.FakeFluke199CPort`, the registry is the empty one `tests/fluke/conftest.py` points every
test here at, and the service's link is a recorder, so no port is opened."""
from __future__ import annotations

import pytest

from metrideck.instruments.fluke import link as link_module
from metrideck.instruments.fluke.profiles import PROFILE_123, PROFILE_199C, PROFILES
from metrideck.instruments.fluke.sim199c import FakeFluke199CPort
from metrideck.instruments.models import MODELS
from metrideck.instruments.registry import HANTEK, Found, InstrumentConfig, add_instrument, load_instruments, scan
from metrideck.service import app, server


@pytest.fixture(autouse=True)
def no_meter_pauses(monkeypatch):
    """The pauses a real meter needs, switched off: the simulated one answers as soon as it is asked."""
    for name in ("_PAUSE_S", "_CHAR_GAP_S", "_SETTLE_S", "_STATUS_PAUSE_S"):
        monkeypatch.setattr(link_module, name, 0.0)
    monkeypatch.setattr(link_module, "_RETRY_PAUSES_S", (0.0, 0.0, 0.0))


def test_the_model_description_agrees_with_the_199c_profile():
    """The table says what the profile says: its channels are the profile's inputs, its readings the profile's
    reading slots. The 199C is addable, unlike a 190, because the scan recognises it by its `ID` reply."""
    model = MODELS["fluke199c"]
    assert PROFILES["fluke199c"] is PROFILE_199C
    assert model.display_name == "Fluke 199C"
    assert model.channels == PROFILE_199C.inputs
    assert model.readings == tuple(PROFILE_199C.reading_fields)
    assert (model.connection, model.has_generator, model.decodable_setup, model.addable) == (
        "serial", False, True, True)
    assert model.captures == frozenset({"normal", "trend"})
    assert model.actions == frozenset({"capture", "measure", "watch", "fluke", "log", "freeze"})


def test_the_registry_accepts_a_199c_and_still_refuses_a_190(tmp_path):
    path = tmp_path / "instruments.json"
    added = add_instrument("fluke199c", "COM9", path=path)
    assert added == InstrumentConfig("fluke199c", "fluke199c", "COM9")
    assert load_instruments(path) == [HANTEK, added]
    for model in ("fluke190", "fluke190-2ch"):
        with pytest.raises(ValueError, match="choose from fluke123,.*fluke199c"):
            add_instrument(model, "COM10", path=path)
    assert load_instruments(path) == [HANTEK, added]


def test_a_scan_finds_a_199c_by_its_id_reply():
    """`scan()` with a fake `open_port` (no real port is opened: `tests/instruments/test_scan.py` isolates the
    same way) answers the 199C's `ID` reply from `id.bin` and reports it as a 199C, with that reply as its
    identity."""
    port = FakeFluke199CPort()

    def open_port(name, baud, *, timeout, write_timeout):
        port.is_open, port.baudrate, port.timeout, port.write_timeout = True, baud, timeout, write_timeout
        return port

    found = scan(list_ports=lambda: ["COM9"], open_port=open_port)
    assert found == [Found("fluke199c", "COM9", port.identity)]
    assert port.identity.split(";")[0] == "FLUKE 199C"
    assert port.log[0] == "ID"                       # it was asked, and nothing else was sent before the answer


def test_the_service_opens_a_199c_slot_with_the_199c_profile(monkeypatch):
    """A real service's slot for a 199C is opened, sped up and closed by its own profile; a 123 still gets the
    123's, which is what the service always gave it."""
    built: list[tuple[str, dict]] = []

    class Recorder:
        def __init__(self, port, **kwargs):
            built.append((port, kwargs))

        def open(self):
            pass

    monkeypatch.setattr(server, "SerialLink", Recorder)
    link = server._open_serial_link(InstrumentConfig("fluke199c", "fluke199c", "COM9"))
    assert isinstance(link, Recorder)
    assert built[-1] == ("COM9", {"profile": PROFILE_199C})
    server._open_serial_link(InstrumentConfig("fluke123", "fluke123", "COM6"))
    assert built[-1] == ("COM6", {"profile": PROFILE_123})


def test_the_fake_service_gives_a_199c_slot_on_its_own_port(monkeypatch):
    """`METRIDECK_FAKE_FLUKE190=199c` (any case) adds a `fluke199c` slot on port FAKE199C, opened as the
    simulated 199C with the 199C's profile; `2` still gives the two-channel 190 and `1` the four-channel one."""
    monkeypatch.setenv("METRIDECK_FAKE_FLUKE190", "199c")
    arguments = app._instruments(fake=True)
    assert InstrumentConfig("fluke199c", "fluke199c", "FAKE199C") in arguments["instruments"]
    meter = arguments["open_fluke_link"](InstrumentConfig("fluke199c", "fluke199c", "FAKE199C"))
    assert meter.profile is PROFILE_199C
    assert meter.identity.split(";")[0] == "FLUKE 199C"
    monkeypatch.setenv("METRIDECK_FAKE_FLUKE190", "199C")
    assert InstrumentConfig("fluke199c", "fluke199c", "FAKE199C") in app._instruments(fake=True)["instruments"]

    monkeypatch.setenv("METRIDECK_FAKE_FLUKE190", "2")
    arguments = app._instruments(fake=True)
    assert InstrumentConfig("fluke190-2ch", "fluke190-2ch", "FAKE190") in arguments["instruments"]
    assert not any(config.model == "fluke199c" for config in arguments["instruments"])

    monkeypatch.setenv("METRIDECK_FAKE_FLUKE190", "1")
    assert InstrumentConfig("fluke190", "fluke190", "FAKE190") in app._instruments(fake=True)["instruments"]


def test_an_unknown_fake_shape_names_the_199c_too(monkeypatch):
    monkeypatch.setenv("METRIDECK_FAKE_FLUKE190", "3")
    with pytest.raises(ValueError, match="199C"):
        app._instruments(fake=True)
