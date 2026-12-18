"""The Fluke 199C's profile, and the profile fields every model now states.

The 199C is the owner's real meter: its values are read from its recorded replies in `fixtures/199c/` (see the
README there), and each one is cited in the profile by the fixture or the bench finding it comes from.
"""
from __future__ import annotations

from pathlib import Path

from metrideck.instruments.fluke import profiles
from metrideck.instruments.fluke.profiles import PROFILE_123, PROFILE_190_II, PROFILE_190_II_2CH, PROFILE_199C

FIXTURES = Path(__file__).parent / "fixtures" / "199c"
ID_REPLY = (FIXTURES / "id.bin").read_bytes().decode("ascii")   # as sent: the CR is kept

# the reading sources of the 190 Series II table (p. 30), which the 123 and the 190 profiles state as they are
SERIES_II_SOURCES = {1: "A", 2: "B", 3: "C", 4: "D", 5: "External", 12: "A over B (or M)", 21: "B over A"}


def test_the_199c_profile_states_the_values_its_recorded_replies_show():
    profile = PROFILE_199C
    assert (profile.model_id, profile.display_name) == ("fluke199c", "Fluke 199C")
    assert profile.inputs == ("A", "B")
    assert profile.normal_trace == {"A": 10, "B": 20}              # QW 10 / QW 20: qw10_scope, qw20_scope
    assert profile.minmax_trace == {}                              # min/max capture is refused, as on a 190
    assert profile.trend_trace == {"R1": 11, "R2": 21}             # QW 11 / QW 21: reading 1 and 2, not A and B
    assert profile.reading_fields == {"R1": 11, "R2": 21}          # qm_table_scope: slots 11 and 21
    assert profile.reading_units == {}
    assert (profile.framing, profile.trend_tuple) == ("190", "min_avg_max")   # qw11_trend: format 0xE2 triplets
    assert profile.trend_stamp == "start"                          # qw11_trend: the stamp marks the FIRST step
    assert profile.screen == (0, 320, 240)                         # qp_scope: the 320 x 240 picture
    assert (profile.baud, profile.transfer_baud) == ("switch", 19200)
    assert profile.qs_registers == range(1, 16)
    assert profile.store_registers == range(1, 16)
    assert profile.recall_holds is False
    assert profile.has_hold is True                                # IS bit 256 seen as HOLD (README)
    assert profile.trend_probe == "is_recording"                   # IS bit 4 while TrendPlot records
    assert profile.b_off_fallback is False
    assert profile.has_cv is True
    assert profile.has_clear_memory is False
    assert profile.screen_text_in_setup is False
    assert profile.id_model_in_setup is False
    assert profile.queries_stop_recording is True                  # QM and QW put a recording into HOLD
    assert profile.reading_sources == {1: "A", 2: "B", 3: "Meter"}  # 1 and 3 seen on the bench; 2 assumed
    assert profile.setup_map == "199c"


def test_the_199c_is_recognised_only_by_its_own_first_identity_field():
    matches = PROFILE_199C.id_match
    assert matches(ID_REPLY)                                       # FLUKE 199C;V08.04;2009-11-05;...
    assert matches(" fluke 199c ;V08.04")                          # the field is compared trimmed and upper
    assert not matches("FLUKE 123;V02.04;1995-01-12;English")
    assert not matches("Fluke-190-502;V01.00;2012-01-01;English")
    assert not matches("FLUKE 192C;V01.00;2009-01-12;English")    # another 190C-series model is not claimed


def test_the_199c_is_registered_under_its_model_id():
    assert profiles.PROFILES["fluke199c"] is PROFILE_199C


def test_the_123_and_190_profiles_state_the_new_fields_as_tabled():
    assert PROFILE_123.trend_stamp == "end"
    assert PROFILE_123.queries_stop_recording is False
    assert PROFILE_123.reading_sources == SERIES_II_SOURCES
    assert PROFILE_123.setup_map == "123"

    assert PROFILE_190_II.trend_stamp == "unknown"
    assert PROFILE_190_II.queries_stop_recording is False
    assert PROFILE_190_II.reading_sources == SERIES_II_SOURCES
    assert PROFILE_190_II.setup_map is None

    # Bench-verified on a real Fluke 190-202 (`V11.46`)
    assert PROFILE_190_II_2CH.trend_stamp == "start"
    assert PROFILE_190_II_2CH.queries_stop_recording is True
    assert PROFILE_190_II_2CH.reading_sources == SERIES_II_SOURCES
    assert PROFILE_190_II_2CH.setup_map == "190-2ch"


def test_replay_is_the_199c_s_alone_among_its_siblings():
    """The 199C answered `RP` on the bench (hardware-notes 199C-7); its siblings share its profile but not that test."""
    assert profiles.PROFILE_199C.has_replay is True
    for sibling in (profiles.PROFILE_192C, profiles.PROFILE_196C, profiles.PROFILE_215C, profiles.PROFILE_225C):
        assert sibling.has_replay is False
