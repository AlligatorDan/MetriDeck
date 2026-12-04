"""What each Fluke ScopeMeter model is: its numbers and the rules that differ between models.

A profile holds no behaviour. `scopemeter.FlukeScopeMeter` reads it to drive a meter, and `link.py` and
`codec.py` read `framing` to frame a reply, so no command, register, trace number, reading slot or screen size
in the shared code names one model. A profile that describes a meter this program has not driven yet says so in
the flags below: they are read where the shared code has a rule for them.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal

from .codec import Framing


def _model_field_is(identity: str, wanted: str) -> bool:
    """True when the first `;` field of an `ID` reply names this model: the only identity check that can be
    made before the meter is opened, and the one every Fluke family answers in the same shape."""
    return identity.split(";")[0].strip().upper() == wanted


def _series_190_ii_is(identity: str, last_digit: str) -> bool:
    """True when the first `;` field of an `ID` reply names a Fluke 190 Series II whose type number ends in
    `last_digit`.

    The 2012 reference names the Series II instruments by type numbers of that shape - `Fluke-190-502`,
    `Fluke-190-504` (p. 5) - and the last digit is the number of channels, which is why the two-channel and
    four-channel profiles accept different endings and a `FLUKE 199C` (a 190-family meter of an older series,
    three digits and a letter) answers neither. The reference never shows an `ID` reply for a Series II, so
    both the spelling of the family name and the type number are an **assumption to verify on hardware**: a
    Series II is accepted here by its first field starting with "FLUKE 190-" (the hyphen the reference writes
    after the family name is allowed for) and ending with the channel count."""
    field = identity.split(";")[0].strip().upper()
    if field.startswith("FLUKE-190-"):
        field = "FLUKE 190-" + field[len("FLUKE-190-"):]
    return field.startswith("FLUKE 190-") and field.endswith(last_digit)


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
    reading_units: dict[str, str]     # reading name -> the unit it is always in; a reading not named here states
                                      # none (a Series II slot's unit is its `QM` table's to say, at the meter)

    framing: Framing                  # the `#0` block framing of a QW/QS/QP reply: sample-block header and
                                      # length width, and the administration layout (`link.py`, `codec.py`)
    trend_tuple: Literal["minmax", "min_avg_max"]       # what one TrendPlot step holds
    trend_stamp_is_end: bool          # does a TrendPlot record's own time stamp mark the time of its newest
                                      # filled step, so `trend()` may subtract the filled steps to place its
                                      # first one? Measured on a 123 bench (its stamp matched the meter clock
                                      # at download); the 2012 Series II reference defines the stamp's fields
                                      # (p. 67) but never says how the stamp relates to the sample grid, so
                                      # for that family nothing is derived and the export times are relative.

    screen: tuple[int, int, int]      # the QP format asked for, then the screen's width and height in dots
    baud: Literal["switch", "fixed"]  # may the link move the meter to `transfer_baud` with `PC`, or not
    transfer_baud: int

    qs_registers: range | None        # the registers `QS` reads; None: `QS` reads the active setup only
    store_registers: range            # the registers `SS` and `RS` use
    recall_holds: bool                # does `RS` leave the meter's display held (frozen) until `AT`?
    has_hold: bool                    # does it have an acquisition HOLD the interface can set and read: `HO`
                                      # freezes the display, IS bit 8 says whether it is held, `AT` runs it
                                      # again. A meter without one is never asked `HO` and never shown as held.
    trend_probe: Literal["qm13", "qw_admin"]            # how this model says whether TrendPlot is on
    b_off_fallback: bool              # may an input that is off be reported as "no trace" rather than an error
    has_cv: bool                      # does it answer `CV` (interface version)?
    has_clear_memory: bool            # does it have `CM`, clearing every memory it holds? The 2012 Series II
                                      # reference has no `CM` in its command list, and Plan 5 keeps the command
                                      # away from that family: on a meter whose setups, captured waveforms and
                                      # saved screens this program does not manage, erasing them all is not a
                                      # 123's command to borrow.
    screen_text_in_setup: bool        # does its setup carry the readable words of the screen?
    id_model_in_setup: bool           # does a saved setup file record the model field of the meter's own `ID`
                                      # reply, and refuse to send a block whose field differs? For a family
                                      # whose members differ from each other - a 190 Series II, whose profile
                                      # name covers them all while its type numbers do not. Which spelling of
                                      # those numbers a meter sends is `id_match`'s standing assumption.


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
    reading_units={f"{channel}.{name}": "s"        # seconds since midnight on the meter's clock
                   for channel in ("A", "B") for name in ("max_time", "avg_time", "min_time")},

    framing="123",
    trend_tuple="minmax",
    trend_stamp_is_end=True,                             # on the 123 bench the record's stamp is its newest
                                                         # pair: its start is the stamp minus the filled steps
    screen=(0, 240, 240),                          # QP 0: the whole screen, Epson graphics
    baud="switch",                                 # 1200 at power-on; PC moves it to 19200 for a transfer
    transfer_baud=19200,

    qs_registers=range(1, 11),                     # as Plan 1 allows: the bench never showed more
    store_registers=range(1, 11),
    recall_holds=False,
    has_hold=False,                                # its command table has no `HO`, and its `IS` table names no
                                                   # bit 8: a 123's display is not something this program freezes
    trend_probe="qm13",                            # QM 13 is refused while TrendPlot is off
    b_off_fallback=True,
    has_cv=True,
    has_clear_memory=True,                         # its command table has `CM`, and the bench has used it
    screen_text_in_setup=True,
    id_model_in_setup=False,                       # its `ID` field is its model name, which the saved `model`
                                                   # already says; Plans 1-4's files carry no other field
)


# A Fluke 190 Series II (the 2012 reference's "190-series-II": type numbers like `Fluke-190-502`). Its numbers
# are the reference's own; where it says nothing, the profile says so and the shared code refuses the feature
# by name rather than doing the 123's thing. The four-channel shape is the one the plan's structure needs -
# inputs C and D, and their traces - and the two-channel one below is what is on the bench (ruling R5).
PROFILE_190_II = FlukeProfile(
    model_id="fluke190",
    display_name="Fluke 190 Series II",
    id_match=lambda identity: _series_190_ii_is(identity, "4"),

    inputs=("A", "B", "C", "D"),
    normal_trace={"A": 10, "B": 20, "C": 50, "D": 60},     # p. 41: scope trace, by input
    minmax_trace={},                                       # p. 41: ScopeRecord reuses 10/20/50/60, so a
                                                            # min/max record is not asked for by number: refused
    trend_trace={"A": 11, "B": 21, "C": 31, "D": 41},       # p. 41: TrendPlot, by input
    reading_fields={"R1": 11, "R2": 21, "R3": 31, "R4": 41},  # pp. 29-31: Series II measurement readings 1-4,
                                                              # named here by display slot: which input each slot
                                                              # reads is the meter's to say (`QM` with no numbers)
    reading_units={},                                       # ... and so is the unit each slot is in

    framing="190",                                          # appendix F: 2-byte admin length, 4-byte sample length
    trend_tuple="min_avg_max",                              # p. 68: a TrendPlot step is a 16-bit triplet
    trend_stamp_is_end=False,                               # review I4: p. 67 defines the stamp's fields but
                                                            # never its place on the sample grid: nothing derived
    screen=(0, 320, 240),                                   # QP 0: Epson graphics; a Series II screen is 4:3
                                                            # (p. 34: format 0,0 is the 320 x 240 printer picture)
    baud="fixed",                                           # p. 25: PC is "not used with 190-series-II"; a
                                                            # Series II has a USB port instead, and stays at 1200
    transfer_baud=1200,

    qs_registers=None,                                      # p. 40: QS answers the active setup; a stored one is
                                                            # read back only by RS
    store_registers=range(1, 16),                           # pp. 26, 48: SS and RS use 1-15 (some setups 1-30)
    recall_holds=True,                                      # p. 48: after RS the meter is in HOLD until AT or HO
    has_hold=True,                                          # p. 21: HO freezes the display; p. 23: IS bit 8 says
                                                            # it is held, and AT runs it again
    trend_probe="qw_admin",                                 # no QM 13 in the 190's table: the downloaded record's
                                                            # trace_result says whether TrendPlot made it
    b_off_fallback=False,
    has_cv=False,                                           # no CV in the 190 reference: never asked
    has_clear_memory=False,                                 # no `CM` in its command list (pp. 14-22), and Plan 5
                                                            # keeps the eraser away from a meter whose memories
                                                            # this program does not manage
    screen_text_in_setup=False,                             # its setup nodes carry no readable screen words here
    id_model_in_setup=True,                                 # p. 5 names the members `Fluke-190-502' and
                                                            # `Fluke-190-504' and this one profile covers them:
                                                            # the meter's own `ID' field says which meter a
                                                            # block came from, however it spells the number
                                                            # (`_series_190_ii_is` keeps that open)
)


# The same Series II with two inputs: the same framing, the same readings, the same rules, and two fewer
# traces to ask for. Kept by `dataclasses.replace` so that a rule changed for one is changed for both, and the
# difference between them is the difference on the front panel.
#
# Its four display slots are kept from the four-channel meter: a Series II has four reading displays whatever
# its number of inputs, and the 2012 reference's own table (p. 29) marks measurements 1-4 as available in
# scope, meter and TrendPlot modes without saying that a two-channel model has fewer. Whether a `Fluke-190-502`
# really answers `QM 31` and `QM 41`, and which input it puts in those two slots, is left for the bench to say
# (ruling R5); the simulator answers all four, with slots 3 and 4 reading A and B.
PROFILE_190_II_2CH = replace(
    PROFILE_190_II,
    model_id="fluke190-2ch",
    display_name="Fluke 190 Series II (2 channels)",
    id_match=lambda identity: _series_190_ii_is(identity, "2"),
    inputs=("A", "B"),
    normal_trace={"A": 10, "B": 20},
    trend_trace={"A": 11, "B": 21},
)


# Every model this FreeScope can drive, by the id the instrument list and a service hello reply use: adding a
# profile here is enough for the service path to reach it (`remote.py` resolves a link's profile from this, and
# the meter layer reads that profile), before any model-specific class exists for it.
PROFILES: dict[str, FlukeProfile] = {profile.model_id: profile for profile in
                                     (PROFILE_123, PROFILE_190_II, PROFILE_190_II_2CH)}


def profile_for(model_id: str | None) -> FlukeProfile | None:
    """The profile of the model id a service hello reply names, or None when this FreeScope has no profile for
    it: the meter is then asked what it is, rather than driven on a guess."""
    return PROFILES.get(model_id) if model_id else None
