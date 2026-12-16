"""`FlukeProfile`, `FlukeScopeMeter` and the 123 profile.

Every number and framing rule Plan 1 fixed for the 123 lives in `PROFILE_123`; `Fluke123` is a thin subclass
of the model that reads them. Where a profile names a variant this MetriDeck has no rule for yet, the shared
code refuses it by name rather than doing the 123's thing. Nothing here touches a serial port, a real meter or
a real service: the service connect goes through an in-process fake transport, and every other meter is built
on a link that refuses to be asked."""
from __future__ import annotations

import contextlib
import dataclasses
import inspect

import pytest

from metrideck.errors import FlukeRejected, ProtocolError
from metrideck.instruments.fluke import Fluke123, profiles
from metrideck.instruments.fluke.profiles import PROFILE_123, FlukeProfile
from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter
from metrideck.instruments.fluke.sim123 import fake_link
from metrideck.service import launch
from metrideck.service.client import RemoteTransport
from metrideck.service.endpoint import Endpoint
from metrideck.waveform import Capture

READING_SUFFIXES = ("main", "sub", "max", "avg", "min", "max_time", "avg_time", "min_time")

# the call surface Plans 1-4 fixed: the parameters as their callers pass them, annotations aside
PLAN_CALL_SURFACE = {
    "__init__": "(self, link)",
    "open": "(port, *, fake=False, fake_mode='scope')",
    "connect": "(instrument='fluke123', *, direct=False, port=None, fake=False, fake_mode='scope', name=None, "
               "kind='client', share=False, wait_s=None, on_wait=None, expect_port=None, cancel=None, "
               "on_socket=None)",
    "hold": "(self, wait_s=None)",
    "capture": "(self, channels='A', *, minmax=False, raw_setup=None)",
    "trend": "(self, channel, *, stop_recording=False)",
}


def call_surface(function) -> str:
    """One callable's parameters, without their annotations or its return type."""
    parts, star = [], False
    for name, parameter in inspect.signature(function).parameters.items():
        if parameter.kind is parameter.KEYWORD_ONLY and not star:
            parts.append("*")
            star = True
        prefix = {parameter.VAR_POSITIONAL: "*", parameter.VAR_KEYWORD: "**"}.get(parameter.kind, "")
        default = "" if parameter.default is parameter.empty else f"={parameter.default!r}"
        parts.append(f"{prefix}{name}{default}")
    return "(" + ", ".join(parts) + ")"


def variant(**changes) -> FlukeProfile:
    """`PROFILE_123` with these fields changed: a stand-in for a ScopeMeter this MetriDeck cannot drive yet."""
    return dataclasses.replace(PROFILE_123, model_id="fluke-test", display_name="Fluke Test", **changes)


class StubLink:
    """A link that answers nothing: it records every command, so a test can see that a refusal sent none.
    `profile` and `model` are what a link carries when the MetriDeck service opened the meter."""

    def __init__(self, *, profile: FlukeProfile = PROFILE_123, model: str = "fluke123",
                 identity: str = "FLUKE 123;V02.04;1995-01-12;English"):
        self.profile, self.model, self.identity = profile, model, identity
        self.asked: list[str] = []

    def exchange(self, command, reply, **kwargs):
        self.asked.append(command)
        raise AssertionError(f"nothing should be sent to the meter here, but {command!r} was")

    def hold(self, wait_s=None):
        return contextlib.nullcontext()

    def close(self):
        pass


class SlotTransport:
    """A service connection whose hello reply names the model of its slot. It answers an identity request only
    when the test gave it an identity to answer with, and reaches the meter for nothing else."""

    def __init__(self, model: str, identity: str | None = None):
        self.model, self._identity = model, identity
        self.asked: list[dict] = []

    def _request(self, request, **kwargs):
        self.asked.append(request)
        if request.get("op") == "fluke_identity" and self._identity is not None:
            return {"identity": self._identity}, b""
        raise AssertionError(f"connecting reached the meter for {request.get('op')}")

    def close(self):
        pass


def serve_service(monkeypatch, transport: SlotTransport) -> list[str]:
    """A service that is already running, whose slot for any instrument is `transport`. Returns the list the
    hello names."""
    hellos: list[str] = []

    def connect(cls, ep, instrument, **kwargs):
        hellos.append(instrument)
        return transport

    monkeypatch.setattr(launch, "ensure_service", lambda directory=None, **kwargs: Endpoint(1, "t", 1))
    monkeypatch.setattr(launch, "fetch_status", lambda ep, **kwargs: {"protocol": 2})
    monkeypatch.setattr(RemoteTransport, "connect", classmethod(connect))
    return hellos


# ---- the 123 profile, and the 123's own call surface -----------------------------------------------------


def test_profile_123_matches_plan_1_values():
    profile = PROFILE_123
    assert isinstance(profile, FlukeProfile)
    assert {field.name for field in dataclasses.fields(FlukeProfile)} == {
        "model_id", "display_name", "id_match", "inputs", "normal_trace", "minmax_trace", "trend_trace",
        "reading_fields", "reading_units", "reading_sources", "framing", "trend_tuple", "trend_stamp",
        "queries_stop_recording", "screen", "baud", "transfer_baud", "qs_registers", "store_registers",
        "recall_holds", "has_hold", "trend_probe", "b_off_fallback", "has_cv", "has_clear_memory",
        "screen_text_in_setup", "id_model_in_setup", "setup_map", "qs_shows_live", "screen_encoding",
        "fast_ps", "has_replay"}
    assert profiles.PROFILES[PROFILE_123.model_id] is PROFILE_123
    assert PROFILE_123.qs_shows_live is False             # the 123's QS n is its stored register (bench: empties)

    assert (profile.model_id, profile.display_name) == ("fluke123", "Fluke 123")
    assert profile.inputs == ("A", "B")
    assert profile.normal_trace == {"A": 11, "B": 21}            # QW: the present trace
    assert profile.minmax_trace == {"A": 10, "B": 20}            # QW: its min/max record
    assert profile.trend_trace == {"A": 10, "B": 20}             # QW: the TrendPlot record
    assert list(profile.reading_fields.items()) == [
        (f"{channel}.{suffix}", first + i)
        for channel, first in (("A", 11), ("B", 21))
        for i, suffix in enumerate(READING_SUFFIXES)]
    assert profile.reading_units == {f"{channel}.{suffix}": "s"  # a log's column unit: its clock's seconds
                                     for channel in ("A", "B") for suffix in READING_SUFFIXES
                                     if suffix.endswith("_time")}
    assert (profile.framing, profile.trend_tuple) == ("123", "minmax")
    assert profile.screen == (0, 240, 240)                       # QP format, then width and height
    assert (profile.baud, profile.transfer_baud) == ("switch", 19200)
    assert profile.qs_registers == range(1, 11) and profile.store_registers == range(1, 11)
    assert (profile.recall_holds, profile.trend_probe, profile.b_off_fallback) == (False, "qm13", True)
    assert profile.trend_stamp == "end"               # on the 123 bench the record's stamp is its newest pair
    assert (profile.has_cv, profile.screen_text_in_setup) == (True, True)
    # Task 3a: a 123 has no HOLD to freeze or to read, and its `ID` field is its model name, which the saved
    # setup file's `model` already says
    assert (profile.has_hold, profile.id_model_in_setup) == (False, False)

    assert profile.id_match("FLUKE 123;V02.04;1995-01-12;English")
    assert profile.id_match(" fluke 123 ;V02.04")                # the field is compared trimmed and upper
    assert not profile.id_match("FLUKE 192B;V01.00;2009-01-12;English")
    assert not profile.id_match("")


def test_fluke123_is_thin_subclass():
    assert issubclass(Fluke123, FlukeScopeMeter)
    assert Fluke123.PROFILE is PROFILE_123
    assert Fluke123.MODEL == "Fluke 123"
    assert Fluke123.READING_FIELDS == PROFILE_123.reading_fields
    for name, surface in PLAN_CALL_SURFACE.items():
        assert call_surface(getattr(Fluke123, name)) == surface, name
    # everything else Plans 1-4 use is inherited: the subclass says which model it is, which link it opens,
    # and what its `connect` looks for in the instrument list when it is not told
    own = {name for name in vars(Fluke123) if not name.startswith("__")}
    assert own == {"PROFILE", "MODEL", "READING_FIELDS", "serial_link", "connect"}


def test_channel_errors_keep_the_123s_words_and_valid_channels_come_from_the_profile():
    """The words Plans 1-4 answer with are the 123's own; which channels are valid is the profile's."""
    link = StubLink()
    meter = Fluke123(link)
    with pytest.raises(ValueError) as refused:
        meter.capture("C")
    assert str(refused.value) == 'channels must be "A", "B" or "AB", not \'C\''
    with pytest.raises(ValueError) as refused:
        meter.trend("C")
    assert str(refused.value) == 'channel must be "A" or "B", not \'C\''
    assert link.asked == []                                      # refused before anything is sent

    four = variant(inputs=("A", "B", "C", "D"))
    link = StubLink(profile=four, model="fluke-test")
    with pytest.raises(ValueError) as refused:
        Fluke123(link).capture("E")
    assert str(refused.value) == 'channels must be "A", "B", "C", "D" or "ABCD", not \'E\''
    with pytest.raises(ValueError) as refused:
        Fluke123(link).trend("E")
    assert str(refused.value) == 'channel must be "A" or "B" or "C" or "D", not \'E\''
    assert link.asked == []


# ---- which profile a meter is driven by ----------------------------------------------------------------


def test_service_connect_picks_profile_from_slot_model(monkeypatch):
    """Through the service the model of the slot, from the hello reply, is what chooses the profile: nothing
    is sent to the meter and no lock is taken to find out which meter it is."""
    transport = SlotTransport("fluke123")
    hellos = serve_service(monkeypatch, transport)

    meter = Fluke123.connect(name="profiles", share=True)
    try:
        assert hellos == ["fluke123"]                            # omitted: the 123's own id in the list
        assert meter.PROFILE is PROFILE_123 and meter.profile is PROFILE_123
        assert meter.MODEL == "Fluke 123" and meter.display_name == "Fluke 123"
        assert meter._link.model == "fluke123"
        assert transport.asked == []                             # no identity read, no lock taken
    finally:
        meter.close()


def test_service_connect_resolves_the_profile_from_the_hello_model_id(monkeypatch):
    """The instrument's id in the list and the model the slot reports are different things: the profile comes
    from the model id in `profiles.PROFILES`, so registering a profile there is all it takes."""
    test_profile = variant()
    monkeypatch.setitem(profiles.PROFILES, "fluke-test", test_profile)
    transport = SlotTransport("fluke-test")
    hellos = serve_service(monkeypatch, transport)

    meter = Fluke123.connect("bench-1", name="profiles", share=True)      # an id that is not the model's
    try:
        assert hellos == ["bench-1"]
        assert meter.profile is test_profile                     # chosen by the hello, not by the caller
        assert meter.display_name == "Fluke Test"
        assert transport.asked == []                             # still no identity read, no lock
    finally:
        meter.close()


def test_an_unknown_slot_model_falls_back_to_the_meter_being_asked_for(monkeypatch):
    """A model id `profiles.PROFILES` has no profile for is not quietly driven as a 123: the meter is asked
    what it is, and the answer decides."""
    transport = SlotTransport("fluke-nobody", identity="FLUKE 192B;V01.00;2009-01-12;English")
    serve_service(monkeypatch, transport)

    with pytest.raises(ProtocolError, match="not as a Fluke 123"):
        Fluke123.connect(name="profiles", share=True)


# ---- profile variants this MetriDeck has no rule for yet -----------------------------------------------


def test_a_model_that_has_no_cv_is_not_asked_for_one():
    link = StubLink(profile=variant(has_cv=False), model="fluke-test")
    assert Fluke123(link).interface_version() == ""
    assert link.asked == []                                      # no command, not even a refused one


def test_a_trend_probe_this_free_scope_cannot_make_is_refused_by_name():
    """The two probes this MetriDeck can make are `qm13` (ask a TrendPlot statistic) and `qw_admin` (read the
    record's own administration block, which is what a Fluke 190 Series II has to use: see
    `test_profile_190`). A profile naming any other is refused by name rather than answered with the 123's."""
    link = StubLink(profile=variant(trend_probe="status_bit"), model="fluke-test")
    with pytest.raises(ProtocolError, match="'status_bit' TrendPlot probe is not yet supported for Fluke Test"):
        Fluke123(link).trend_active()
    assert link.asked == []


def test_a_trend_plot_step_this_free_scope_cannot_read_is_refused_before_it_is_downloaded():
    """A step of two (a 123's min/max pair) and a step of three (a 190 Series II's minimum, average and
    maximum: see `test_profile_190`) are laid out here; any other shape is refused before the download,
    rather than read as something else's step."""
    link = StubLink(profile=variant(trend_tuple="min_max_avg_count"), model="fluke-test")
    with pytest.raises(ProtocolError,
                       match="min_max_avg_count TrendPlot step is not yet supported for Fluke Test"):
        Fluke123(link).trend("A")
    assert link.asked == []


def test_block_framing_this_codec_has_no_table_for_is_refused_by_name():
    """The 123 and 190 families have block tables in `codec.WAVEFORM_FRAMINGS`; a family with none is refused
    by name rather than framed with another family's headers and widths."""
    link = StubLink(profile=variant(framing="123B"), model="fluke-test")
    with pytest.raises(ProtocolError, match="'123B' block framing is not yet supported for Fluke Test"):
        Fluke123(link).trend("A")
    assert link.asked == []


def test_the_setup_words_and_the_setup_map_are_used_only_when_the_profile_says_so():
    """The 123's setup reads as it always did. A model whose setup carries no readable words gets none, and a
    model family this MetriDeck has no setup map for is told so rather than answered with the 123's words."""
    with Fluke123(fake_link(mode="scope")) as meter:
        assert meter.setup().text
        assert meter.settings()

    link = fake_link(mode="scope")
    link.profile = variant(screen_text_in_setup=False)
    with Fluke123(link) as meter:
        assert meter.setup().text == ""

    link = fake_link(mode="scope")
    link.profile = variant(framing="190", setup_map=None)   # no map for this family: refused by name
    with Fluke123(link) as meter:
        assert meter.setup().text                     # the words are one rule, the map another
        with pytest.raises(ProtocolError,
                           match="setup settings of framing '190' is not yet supported for Fluke Test"):
            meter.settings()


# ---- the CLI's B-off fallback ----------------------------------------------------------------------------


class CaptureStub:
    """A meter whose AB capture is refused the way an off B is, as the CLI's fallback sees it."""

    def __init__(self, profile: FlukeProfile):
        self.profile = profile
        self.tries: list[str] = []

    def capture(self, channels: str, *, minmax: bool = False) -> tuple[Capture, dict[str, str]]:
        self.tries.append(channels)
        if channels == "AB":
            raise FlukeRejected(f"QW {self.profile.normal_trace['B']}", 2, 0, "no trace")
        return Capture({}, False), {}

    def reading(self, name: str) -> float:
        raise FlukeRejected(f"QM {self.profile.reading_fields[name]}", 2, 0, "not available")


def test_the_cli_drops_an_off_b_only_when_the_profile_allows_it(capsys):
    from metrideck import cli_fluke

    captured = cli_fluke._capture_inputs(CaptureStub(PROFILE_123))
    assert captured.traces == {}                                 # A alone, as before
    assert "B not captured: channel B is off" in capsys.readouterr().err

    stub = CaptureStub(variant(b_off_fallback=False))
    with pytest.raises(FlukeRejected):
        cli_fluke._capture_inputs(stub)
    assert stub.tries == ["AB"]                                  # no second try, and no advice
    assert "B not captured" not in capsys.readouterr().err
