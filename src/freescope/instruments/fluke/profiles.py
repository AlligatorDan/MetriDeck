"""What each Fluke ScopeMeter model is: its numbers and the rules that differ between models.

A profile holds no behaviour. `scopemeter.FlukeScopeMeter` reads it to drive a meter, and `link.py` and
`codec.py` read `framing` to frame a reply, so no command, register, trace number, reading slot or screen size
in the shared code names one model. A profile that describes a meter this program has not driven yet says so in
the flags below: they are read where the shared code has a rule for them.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from .codec import Framing


def _model_field_is(identity: str, wanted: str) -> bool:
    """True when the first `;` field of an `ID` reply names this model: the only identity check that can be
    made before the meter is opened, and the one every Fluke family answers in the same shape."""
    return identity.split(";")[0].strip().upper() == wanted


@dataclass(frozen=True)
class FlukeProfile:
    """The model-specific part of driving a Fluke ScopeMeter."""

    model_id: str                     # the instrument registry's id, which a service link carries
    display_name: str                 # what the meter is called in a sentence, and in a saved setup file
    id_match: Callable[[str], bool]   # does this `ID` reply name a meter of this model?

    inputs: tuple[str, ...]           # the meter's inputs, in the order FreeScope numbers its channels
    normal_trace: dict[str, int]      # QW number of each input's present trace
    minmax_trace: dict[str, int]      # ... and of its min/max record (empty: min/max capture refused)
    trend_trace: dict[str, int]       # ... and of its TrendPlot record
    reading_fields: dict[str, int]    # reading name -> QM number

    framing: Framing                  # the `#0` block framing of a QW/QS/QP reply: sample-block header and
                                      # length width, and the administration layout (`link.py`, `codec.py`)
    trend_tuple: Literal["minmax", "min_avg_max"]       # what one TrendPlot step holds

    screen: tuple[int, int, int]      # the QP format asked for, then the screen's width and height in dots
    baud: Literal["switch", "fixed"]  # may the link move the meter to `transfer_baud` with `PC`, or not
    transfer_baud: int

    qs_registers: range | None        # the registers `QS` reads; None: `QS` reads the active setup only
    store_registers: range            # the registers `SS` and `RS` use
    recall_holds: bool                # does `RS` leave the meter's display held (frozen) until `AT`?
    trend_probe: Literal["qm13", "qw_admin"]            # how this model says whether TrendPlot is on
    b_off_fallback: bool              # may an input that is off be reported as "no trace" rather than an error
    has_cv: bool                      # does it answer `CV` (interface version)?
    screen_text_in_setup: bool        # does its setup carry the readable words of the screen?


PROFILE_123 = FlukeProfile(
    model_id="fluke123",
    display_name="Fluke 123",
    id_match=lambda identity: _model_field_is(identity, "FLUKE 123"),

    inputs=("A", "B"),
    normal_trace={"A": 11, "B": 21},
    minmax_trace={"A": 10, "B": 20},
    trend_trace={"A": 10, "B": 20},                # the same record, while TrendPlot is on
    reading_fields={f"{channel}.{name}": first + i
                    for channel, first in (("A", 11), ("B", 21))
                    for i, name in enumerate(("main", "sub", "max", "avg", "min", "max_time", "avg_time",
                                              "min_time"))},

    framing="123",
    trend_tuple="minmax",
    screen=(0, 240, 240),                          # QP 0: the whole screen, Epson graphics
    baud="switch",                                 # 1200 at power-on; PC moves it to 19200 for a transfer
    transfer_baud=19200,

    qs_registers=range(1, 11),                     # as Plan 1 allows: the bench never showed more
    store_registers=range(1, 11),
    recall_holds=False,
    trend_probe="qm13",                            # QM 13 is refused while TrendPlot is off
    b_off_fallback=True,
    has_cv=True,
    screen_text_in_setup=True,
)


# Every model this FreeScope can drive, by the id the instrument list and a service hello reply use: adding a
# profile here is enough for the service path to reach it (`remote.py` resolves a link's profile from this, and
# the meter layer reads that profile), before any model-specific class exists for it.
PROFILES: dict[str, FlukeProfile] = {PROFILE_123.model_id: PROFILE_123}


def profile_for(model_id: str | None) -> FlukeProfile | None:
    """The profile of the model id a service hello reply names, or None when this FreeScope has no profile for
    it: the meter is then asked what it is, rather than driven on a guess."""
    return PROFILES.get(model_id) if model_id else None
