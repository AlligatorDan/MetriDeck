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


#: What a `QM` reply's reading source number means for a Fluke 190 Series II (the reference's own table of
#: 190-series-II sources, p. 30), and for the 123 that shares the table. A 199C names its own sources.
SERIES_II_READING_SOURCES: dict[int, str] = {1: "A", 2: "B", 3: "C", 4: "D", 5: "External",
                                             12: "A over B (or M)", 21: "B over A"}


@dataclass(frozen=True)
class FlukeProfile:
    """The model-specific part of driving a Fluke ScopeMeter."""

    model_id: str                     # the instrument registry's id, which a service link carries
    display_name: str                 # what the meter is called in a sentence, and in a saved setup file
    id_match: Callable[[str], bool]   # does this `ID` reply name a meter of this model?

    inputs: tuple[str, ...]           # the meter's inputs, in the order MetriDeck numbers its channels
    normal_trace: dict[str, int]      # QW number of each input's present trace
    minmax_trace: dict[str, int]      # ... and of its min/max record (empty: min/max capture refused)
    trend_trace: dict[str, int]       # ... and of its TrendPlot record
    reading_fields: dict[str, int]    # reading name -> QM number
    reading_units: dict[str, str]     # reading name -> the unit it is always in; a reading not named here states
                                      # none (a Series II slot's unit is its `QM` table's to say, at the meter)
    reading_sources: dict[int, str]   # a `QM` reply's source number -> the input or meter it names, for a model
                                      # whose readings are named by display slot; a number not here reads "source n"

    framing: Framing                  # the `#0` block framing of a QW/QS/QP reply: sample-block header and
                                      # length width, and the administration layout (`link.py`, `codec.py`)
    trend_tuple: Literal["minmax", "min_avg_max"]       # what one TrendPlot step holds
    trend_stamp: Literal["end", "start", "unknown"]     # where a TrendPlot record's own time stamp sits on its
                                      # filled grid: "end" - at its newest filled step, so `trend()` may subtract
                                      # the filled steps to place its first one (measured on a 123 bench: its
                                      # stamp matched the meter clock at download); "start" - at its first step
                                      # (the 199C's record, `fixtures/199c/README.md`); "unknown" - the 2012
                                      # Series II reference defines the stamp's fields (p. 67) but never says
                                      # where it sits, so nothing is derived and the export times are relative.
    queries_stop_recording: bool      # does a `QM` or `QW` request put this meter in HOLD and end a TrendPlot that
                                      # is recording (the 199C, measured on the bench)? Where it does, the shared
                                      # code must not send such a request without the caller's say-so.

    screen: tuple[int, int, int]      # the QP format asked for, then the screen's width and height in dots
    baud: Literal["switch", "fixed"]  # may the link move the meter to `transfer_baud` with `PC`, or not
    transfer_baud: int

    qs_registers: range | None        # the registers `QS` reads; None: `QS` reads the active setup only
    store_registers: range            # the registers `SS` and `RS` use
    recall_holds: bool                # does `RS` leave the meter's display held (frozen) until `AT`?
    has_hold: bool                    # does it have an acquisition HOLD the interface can set and read: `HO`
                                      # freezes the display, IS bit 8 says whether it is held, `AT` runs it
                                      # again. A meter without one is never asked `HO` and never shown as held.
    trend_probe: Literal["qm13", "qw_admin", "is_recording"]  # how this model says whether TrendPlot is on; the
                                                              # 199C's IS bit 4 says it is recording
    b_off_fallback: bool              # may an input that is off be reported as "no trace" rather than an error
    has_cv: bool                      # does it answer `CV` (interface version)?
    has_clear_memory: bool            # may MetriDeck send it `CM`, clearing every memory it holds? The 2012
                                      # Series II reference documents `CM` (p. 16), but Plan 5 keeps MetriDeck
                                      # from sending it to that family: on a meter whose setups, captured
                                      # waveforms and saved screens this program does not manage, erasing them
                                      # all is not something to offer.
    screen_text_in_setup: bool        # does its setup carry the readable words of the screen?
    id_model_in_setup: bool           # does a saved setup file record the model field of the meter's own `ID`
                                      # reply, and refuse to send a block whose field differs? For a family
                                      # whose members differ from each other - a 190 Series II, whose profile
                                      # name covers them all while its type numbers do not. Which spelling of
                                      # those numbers a meter sends is `id_match`'s standing assumption.
    setup_map: Literal["123", "199c", "190-2ch"] | None   # which decoder reads this model's setup nodes into its
                                      # scales, positions and settings (`scopemeter._SETUP_MAPS`); None: none
    qs_shows_live: bool = False       # does `QS n` answer the LIVE setup rather than what register n holds? Then
                                      # a register's `QS` reply says nothing about its contents: the memory list
                                      # shows no contents for it, and nothing is decided from it
    screen_encoding: Literal["epson", "fbrle2d"] = "epson"  # how `QP` sends the screen: Epson raster stream
                                      # (`QP <fmt>,0`), or block-transferred FBRLE2D color (`QP 0,<fmt>,B`)
    fast_ps: bool = False             # send PS setup block whole on USB VCP links (bench-verified on 190-202)
    has_replay: bool = False          # supports `RP` replay buffer queries and frame selection (190-202)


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
    reading_sources=SERIES_II_READING_SOURCES,     # its readings are named by input, so this is never asked

    framing="123",
    trend_tuple="minmax",
    trend_stamp="end",                                   # on the 123 bench the record's stamp is its newest
                                                         # pair: its start is the stamp minus the filled steps
    queries_stop_recording=False,                        # its TrendPlot is not stopped by a QM or QW (no bench fact)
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
    setup_map="123",                               # its setup nodes are decoded from the bench (`setup_map_123`)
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
    reading_sources=SERIES_II_READING_SOURCES,              # p. 30: the sources a slot's `QM` table can name

    framing="190",                                          # appendix F: 2-byte admin length, 4-byte sample length
    trend_tuple="min_avg_max",                              # p. 68: a TrendPlot step is a 16-bit triplet
    trend_stamp="unknown",                                  # review I4: p. 67 defines the stamp's fields but
                                                            # never its place on the sample grid: nothing derived
    queries_stop_recording=False,                           # no bench fact that a QM or QW stops a recording here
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
    has_clear_memory=False,                                 # it has `CM` (p. 16); Plan 5 keeps MetriDeck from
                                                            # sending it to a meter whose memories this program
                                                            # does not manage
    screen_text_in_setup=False,                             # its setup nodes carry no readable screen words here
    id_model_in_setup=True,                                 # p. 5 names the members `Fluke-190-502' and
                                                            # `Fluke-190-504' and this one profile covers them:
                                                            # the meter's own `ID' field says which meter a
                                                            # block came from, however it spells the number
                                                            # (`_series_190_ii_is` keeps that open)
    setup_map=None,                                         # no setup map of its own: its setup nodes are not decoded
)


# Two-channel Fluke 190 Series II, bench-verified on a Fluke 190-202 (`FLUKE 190-202;V11.46;2017-07-25`,
# `tests/fluke/fixtures/190-202/` and `docs/hardware-notes.md` section "Fluke 190-202 ScopeMeter").
#
# Key differences verified on the 190-202 relative to the 2012 programming reference's four-channel baseline:
# - All four reading slots (`R1`..`R4`, `QM 11/21/31/41`) work in scope mode.
# - TrendPlot records live on `QW 11`, `QW 21`, `QW 51` and `QW 61` (`R1`..`R4`; `QW 31`/`41` return ack 2,
#   contrary to p. 41's table), with `IS` bit 4 ("Recording"), first-step timestamps (`trend_stamp="start"`),
#   and the same recording-stop guard as the 199C (`queries_stop_recording=True`).
# - `QP 0,12,B` (and `QP 0,0`) transfers a 320x240 full-color `FBRLE2D` image via `0\r` `#0` block transfer.
# - `CV` answers `1993.0`, and `QS` nodes match `setup_map_199c` plus reading slots 3 and 4 (`setup_map="190-2ch"`).
PROFILE_190_II_2CH = replace(
    PROFILE_190_II,
    model_id="fluke190-2ch",
    display_name="Fluke 190 Series II (2 channels)",
    id_match=lambda identity: _series_190_ii_is(identity, "2"),
    inputs=("A", "B"),
    normal_trace={"A": 10, "B": 20},
    trend_trace={"R1": 11, "R2": 21, "R3": 51, "R4": 61},
    trend_stamp="start",
    queries_stop_recording=True,
    trend_probe="is_recording",
    screen=(12, 320, 240),
    screen_encoding="fbrle2d",
    has_cv=True,
    setup_map="190-2ch",
    fast_ps=True,
    has_replay=True,
)


# The owner's Fluke 199C (`FLUKE 199C;V08.04;2009-11-05`). Its values come from two sources: the recorded replies in
# `tests/fluke/fixtures/199c/` (the README there says which command and meter state each one is) and the bench log,
# `.superpowers/sdd/2026-11-29-fluke-190-and-followups/199c/findings.md`, cited below as "findings.md, <date time>
# <name>". A value marked "plan setting" comes from neither: it is the plan's choice, not a measurement. A value
# marked "bench assumption" is one the bench did not settle. Its two inputs are A and B, but its TrendPlot and its
# readings are named by display slot: `QW 11` and `QW 21` are reading 1 and reading 2.
PROFILE_199C = FlukeProfile(
    model_id="fluke199c",                          # plan setting: the registry id the plan names
    display_name="Fluke 199C",
    id_match=lambda identity: _model_field_is(identity, "FLUKE 199C"),   # the `ID` reply: id.bin

    inputs=("A", "B"),
    normal_trace={"A": 10, "B": 20},               # QW 10 and QW 20: qw10_scope.bin, qw20_scope.bin
    minmax_trace={},                               # plan setting: no min/max record is asked for by number, refused
                                                   # as on a 190 (not benched)
    trend_trace={"R1": 11, "R2": 21},              # QW 11 and QW 21 are the TrendPlot of readings 1 and 2:
                                                   # qw11_trend.bin, qw21_trend.bin
    reading_fields={"R1": 11, "R2": 21},           # QM 11 and QM 21: qm_table_scope.bin (slots 11 and 21)
    reading_units={},                              # plan setting: no unit is stated here; the QM table says it
    reading_sources={1: "A", 2: "B", 3: "Meter"},  # 1 (A): qm_table_scope.bin and findings.md, 2026-12-05 11:06
                                                   # (readings on); 3 (the meter input): qm_table_meter.bin and
                                                   # findings.md, 2026-12-05 13:40 meter mode; 2 (B) is a bench
                                                   # assumption, not seen

    framing="190",                                 # the `#0` framing of qw10_scope.bin and qw11_trend.bin
    trend_tuple="min_avg_max",                     # qw11_trend.bin: format 0xE2, signed 16-bit min/avg/max triplets
    trend_stamp="start",                           # qw11_trend.bin: the stamp is the record's FIRST step
    queries_stop_recording=True,                   # findings.md, 2026-12-05 11:57, 12:15 and 12:18 stop checks: a QM
                                                   # or QW while recording put the meter in HOLD and ended the recording
    screen=(0, 320, 240),                          # qp_scope.bin: the 320 x 240 picture
    baud="switch",                                 # findings.md, 2026-12-05 13:51 command trial: PC 19200 was accepted
                                                   # at open and IS confirmed it; close() sent PC 1200 and a plain
                                                   # 1200-baud ID then answered
    transfer_baud=19200,                           # findings.md, 2026-12-05 13:51 command trial (as above)

    qs_registers=range(1, 16),                     # findings.md, 2026-12-05 14:05 setup registers: QS 1 and QS 15
                                                   # answered a setup; QS 16 gave ack 2
    qs_shows_live=True,                            # hardware-notes.md 199C-6, 2026-12-14: QS 15 answered the live
                                                   # setup (AUTO on, and a reading just written to the live setup),
                                                   # while RS 15 recalled the stored one (AUTO off, B off)
    store_registers=range(1, 16),                  # findings.md, 2026-12-05 14:05 setup registers: SS 1..15 accepted;
                                                   # SS 0, 16 and 17 gave ack 2
    recall_holds=False,                            # findings.md, 2026-12-05 14:05: IS showed no HOLD after RS 1
    has_hold=True,                                 # findings.md, 2026-12-05 13:51: HO set IS bit 256 and AT cleared it
    has_replay=True,                               # hardware-notes 199C-7, bench 2026-12-17: RP answered "22,0", RP -1
                                                   # and RP -2 set HOLD and QW sent the past screen, AT went live
    trend_probe="is_recording",                    # IS bit 4 = Recording (12364): README and findings.md, 11:57,
                                                   # 12:15 and 12:18
    b_off_fallback=False,                          # plan setting, not benched: input B was on throughout. An input
                                                   # that is off is reported as an error, not guessed as "no trace"
    has_cv=True,                                   # findings.md, 2026-12-05 13:51 command trial: CV answered "1993.0"
    has_clear_memory=False,                        # plan setting: CM was never sent to the 199C, and MetriDeck does
                                                   # not manage its memories
    screen_text_in_setup=False,                    # plan setting, not checked on the bench
    id_model_in_setup=False,                       # plan setting, not checked on the bench: the file's `model` says it
    setup_map="199c",                              # plan setting (the plan's 199C setup map); its decoder,
                                                   # setup_map_199c, is checked against qs_scope_200us.bin and
                                                   # qs_scope_1ms.bin
)


# Protocol-compatible siblings of the Fluke 123 (same 120-series optical serial protocol and framing;
# not yet individually hardware-verified — `MODELS[id].tested_firmware` is None).
PROFILE_124 = replace(
    PROFILE_123,
    model_id="fluke124",
    display_name="Fluke 124",
    id_match=lambda identity: _model_field_is(identity, "FLUKE 124"),
)
PROFILE_125 = replace(
    PROFILE_123,
    model_id="fluke125",
    display_name="Fluke 125",
    id_match=lambda identity: _model_field_is(identity, "FLUKE 125"),
)

# Protocol-compatible siblings of the Fluke 199C (same 190C/215C/225C optical serial protocol and
# `queries_stop_recording` safety guard; not yet individually hardware-verified — `tested_firmware` is None).
PROFILE_192C = replace(
    PROFILE_199C,
    model_id="fluke192c",
    display_name="Fluke 192C",
    id_match=lambda identity: _model_field_is(identity, "FLUKE 192C"),
    has_replay=False,                              # RP was benched on the 199C only
)
PROFILE_196C = replace(
    PROFILE_199C,
    model_id="fluke196c",
    display_name="Fluke 196C",
    id_match=lambda identity: _model_field_is(identity, "FLUKE 196C"),
    has_replay=False,                              # RP was benched on the 199C only
)
PROFILE_215C = replace(
    PROFILE_199C,
    model_id="fluke215c",
    display_name="Fluke 215C",
    id_match=lambda identity: _model_field_is(identity, "FLUKE 215C"),
    has_replay=False,                              # RP was benched on the 199C only
)
PROFILE_225C = replace(
    PROFILE_199C,
    model_id="fluke225c",
    display_name="Fluke 225C",
    id_match=lambda identity: _model_field_is(identity, "FLUKE 225C"),
    has_replay=False,                              # RP was benched on the 199C only
)


# Every model this MetriDeck can drive, by the id the instrument list and a service hello reply use: adding a
# profile here is enough for the service path to reach it (`remote.py` resolves a link's profile from this, and
# the meter layer reads that profile), before any model-specific class exists for it.
PROFILES: dict[str, FlukeProfile] = {profile.model_id: profile for profile in (
    PROFILE_123, PROFILE_124, PROFILE_125,
    PROFILE_190_II, PROFILE_190_II_2CH,
    PROFILE_199C, PROFILE_192C, PROFILE_196C, PROFILE_215C, PROFILE_225C,
)}


def profile_for(model_id: str | None) -> FlukeProfile | None:
    """The profile of the model id a service hello reply names, or None when this MetriDeck has no profile for
    it: the meter is then asked what it is, rather than driven on a guess."""
    return PROFILES.get(model_id) if model_id else None
