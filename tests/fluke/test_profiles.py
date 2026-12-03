"""`FlukeProfile`, `FlukeScopeMeter` and the 123 profile.

Every number and framing rule Plan 1 fixed for the 123 lives in `PROFILE_123`; `Fluke123` is a thin subclass
of the model that reads them. Nothing here touches a serial port, a real meter or a real service: the service
connect goes through an in-process fake transport."""
from __future__ import annotations

import dataclasses
import inspect

from freescope.instruments.fluke import Fluke123
from freescope.instruments.fluke.profiles import PROFILE_123, FlukeProfile
from freescope.instruments.fluke.scopemeter import FlukeScopeMeter
from freescope.service import launch
from freescope.service.client import RemoteTransport
from freescope.service.endpoint import Endpoint

READING_SUFFIXES = ("main", "sub", "max", "avg", "min", "max_time", "avg_time", "min_time")

# the call surface Plans 1-4 fixed: the parameters as their callers pass them, annotations aside. `connect`'s
# `instrument` is now None for every model, meaning "the profile's own model id"; for the 123 that is still
# "fluke123", which the third test checks is what reaches the service.
PLAN_CALL_SURFACE = {
    "__init__": "(self, link)",
    "open": "(port, *, fake=False, fake_mode='scope')",
    "connect": "(instrument=None, *, direct=False, port=None, fake=False, fake_mode='scope', name=None, "
               "kind='client', share=False, wait_s=None, on_wait=None, expect_port=None, cancel=None, "
               "on_socket=None)",
    "hold": "(self, wait_s=None)",
    "capture": "(self, channels='A', *, minmax=False)",
    "trend": "(self, channel)",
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


def test_profile_123_matches_plan_1_values():
    profile = PROFILE_123
    assert isinstance(profile, FlukeProfile)
    assert {field.name for field in dataclasses.fields(FlukeProfile)} == {
        "model_id", "display_name", "id_match", "inputs", "normal_trace", "minmax_trace", "trend_trace",
        "reading_fields", "framing", "trend_tuple", "screen", "baud", "transfer_baud", "qs_registers",
        "store_registers", "recall_holds", "trend_probe", "b_off_fallback", "has_cv", "screen_text_in_setup"}

    assert (profile.model_id, profile.display_name) == ("fluke123", "Fluke 123")
    assert profile.inputs == ("A", "B")
    assert profile.normal_trace == {"A": 11, "B": 21}            # QW: the present trace
    assert profile.minmax_trace == {"A": 10, "B": 20}            # QW: its min/max record
    assert profile.trend_trace == {"A": 10, "B": 20}             # QW: the TrendPlot record
    assert list(profile.reading_fields.items()) == [
        (f"{channel}.{suffix}", first + i)
        for channel, first in (("A", 11), ("B", 21))
        for i, suffix in enumerate(READING_SUFFIXES)]
    assert (profile.framing, profile.trend_tuple) == ("123", "minmax")
    assert profile.screen == (0, 240, 240)                       # QP format, then width and height
    assert (profile.baud, profile.transfer_baud) == ("switch", 19200)
    assert profile.qs_registers == range(1, 11) and profile.store_registers == range(1, 11)
    assert (profile.recall_holds, profile.trend_probe, profile.b_off_fallback) == (False, "qm13", True)
    assert (profile.has_cv, profile.screen_text_in_setup) == (True, True)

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
    # everything else Plans 1-4 use is inherited: the subclass only says which model it is and which link it
    # opens
    own = {name for name in vars(Fluke123) if not name.startswith("__")}
    assert own == {"PROFILE", "MODEL", "READING_FIELDS", "serial_link"}


def test_service_connect_picks_profile_from_slot_model(monkeypatch):
    """Through the service the model of the slot, from the hello reply, is what chooses the profile: nothing
    is sent to the meter and no lock is taken to find out which meter it is."""
    asked, hellos = [], []

    class SlotTransport:
        """A service connection whose hello reply says the slot holds a `fluke123`, and which no request
        for the meter's identity or its lock may reach."""

        model = "fluke123"

        def _request(self, request, **kwargs):
            asked.append(request)
            raise AssertionError(f"connecting reached the meter for {request.get('op')}")

        def close(self):
            pass

    def connect(cls, ep, instrument, **kwargs):
        hellos.append(instrument)
        return SlotTransport()

    monkeypatch.setattr(launch, "ensure_service", lambda directory=None, **kwargs: Endpoint(1, "t", 1))
    monkeypatch.setattr(launch, "fetch_status", lambda ep, **kwargs: {"protocol": 2})
    monkeypatch.setattr(RemoteTransport, "connect", classmethod(connect))

    meter = Fluke123.connect(name="profiles", share=True)
    try:
        assert hellos == ["fluke123"]                            # omitted: the profile's own model id
        assert meter.PROFILE is PROFILE_123 and meter.MODEL == "Fluke 123"
        assert meter._link.model == "fluke123"
        assert asked == []                                       # no identity read, no lock taken
    finally:
        meter.close()
