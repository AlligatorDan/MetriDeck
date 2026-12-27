"""Status model: service status dict -> what the status bar shows and what is allowed."""
import calendar
import dataclasses
import time

import pytest

from metrideck.auxio.types import ErrorEntry, Lock
from metrideck.desk.status import StatusView, board_of, board_view, instrument_view, view
from metrideck.outputs.wire import to_wire

from auxio.rig import Rig

ME = 999
SINCE = calendar.timegm((2026, 11, 18, 14, 32, 5, 0, 0, 0))     # 14:32 UTC
NOW = SINCE + 3600.0


def _status(holder=None, clients=(), usb="open"):
    return {"usb": usb, "resource": "USB0::fake", "holder": holder, "waiting": [], "clients": list(clients)}


def _slot_public(state="closed", error=None, identity=None, holder=None, since=None, retiring=False):
    """One entry of a protocol-2 status's `instruments` dict: the meter's slot, as the service publishes it."""
    return {"id": "fluke123", "model": "fluke123", "port": "COM6", "state": state, "error": error,
            "identity": identity, "holder": holder, "since": since, "waiting": [], "retiring": retiring}


def _client(name, pid, kind="client", share=False, cid=1, instrument=None):
    client = {"id": cid, "name": name, "pid": pid, "kind": kind, "share": share}
    if instrument is not None:                      # a protocol-2 status says which instrument it is on
        client["instrument"] = instrument
    return client


def test_status_texts(monkeypatch):
    monkeypatch.setattr(time, "localtime", time.gmtime)        # "since" shown in local time: pin it to UTC

    free = view(_status(), ME)
    assert free == StatusView("green", "Free", None, True, None, None)

    holder = {**_client("pytest", 4120), "since": SINCE, "activity": "capture 37 %"}
    held = view(_status(holder, [_client("pytest", 4120)]), ME)
    assert held.color == "amber"
    assert held.text == "In use by pytest (PID 4120) since 14:32 · capture 37 %"
    assert held.holder == holder
    assert held.can_use_scope is False
    assert held.reason == "waiting for pytest"

    quiet = view(_status({**holder, "activity": None}), ME)
    assert quiet.text == "In use by pytest (PID 4120) since 14:32"

    usb_error = view(_status(usb="error"), ME)
    assert (usb_error.color, usb_error.text) == ("red", "Scope not connected")
    assert usb_error.can_use_scope is False and usb_error.reason == "scope not connected"

    down = view(None, ME)
    assert (down.color, down.text) == ("red", "Scope service not running")
    assert down.can_use_scope is False and down.reason == "scope service not running"

    shared = view(_status(clients=[_client("MetriDeck", ME, "gui", cid=1),
                                   _client("notebook", 77, share=True, cid=2)]), ME)
    assert shared.settings_locked_by == "notebook (PID 77)"
    assert shared.can_use_scope is True and shared.color == "green"


def test_gui_holders_do_not_block_scope_use(monkeypatch):
    monkeypatch.setattr(time, "localtime", time.gmtime)
    me = {**_client("MetriDeck", ME, "gui"), "since": SINCE, "activity": None}
    mine = view(_status(me), ME)
    assert mine.color == "amber" and mine.can_use_scope is True and mine.reason is None
    other_gui = {**_client("MetriDeck", 5, "gui"), "since": SINCE, "activity": None}
    assert view(_status(other_gui), ME).can_use_scope is True
    # same PID but not a gui (e.g. a script in the same process) is not "me"
    script = {**_client("helper", ME, "client"), "since": SINCE, "activity": None}
    assert view(_status(script), ME).can_use_scope is False


def test_own_share_client_does_not_lock_settings():
    st = _status(clients=[_client("MetriDeck", ME, "gui", share=True)])
    assert view(st, ME).settings_locked_by is None


# ---- a protocol-2 status: every instrument ---------------------------------------------------

def test_view_ignores_fluke_share_clients():
    """A meter's share client does not lock the scope's settings; a client of the Hantek (or of no named
    instrument, as a protocol-1 connection has) still does."""
    fluke_only = _status(clients=[_client("MetriDeck", ME, "gui", share=True, cid=1, instrument="hantek"),
                                  _client("fluke-tool", 77, share=True, cid=2, instrument="fluke123")])
    shown = view(fluke_only, ME)
    assert shown.settings_locked_by is None
    assert (shown.color, shown.can_use_scope) == ("green", True)

    hantek = _status(clients=[_client("notebook", 77, share=True, cid=2, instrument="hantek")])
    assert view(hantek, ME).settings_locked_by == "notebook (PID 77)"
    old = _status(clients=[_client("script", 78, share=True, cid=3)])
    assert view(old, ME).settings_locked_by == "script (PID 78)"


def test_instrument_view_states(monkeypatch):
    """One `instruments` entry of a protocol-2 status, for the instrument list and the meter panels."""
    monkeypatch.setattr(time, "localtime", time.gmtime)            # "since" is shown in local time

    gone = instrument_view(None, ME)                              # no service, older service, not loaded yet
    assert (gone.color, gone.text) == ("red", "Not available")
    assert gone.can_use_scope is False and gone.reason == gone.text

    retiring = instrument_view(_slot_public(state="open", retiring=True), ME)
    assert (retiring.color, retiring.text) == ("amber", "Being removed")
    assert retiring.can_use_scope is False and retiring.reason == retiring.text

    broken = instrument_view(_slot_public(state="error", error="Access is denied for COM6"), ME)
    assert (broken.color, broken.text) == ("red", "Access is denied for COM6")
    # every operation opens the port again: the panel keeps Refresh/Retry live
    assert broken.can_use_scope is True and broken.reason is None

    held = _slot_public(state="open", identity="FLUKE 123;V02.04",
                        holder=_client("pytest", 4120, instrument="fluke123"), since=SINCE)
    taken = instrument_view(held, ME)
    assert taken.color == "amber"
    assert taken.text == "In use by pytest (PID 4120) since 14:32"
    assert taken.holder == held["holder"]
    assert taken.can_use_scope is False and taken.reason == "waiting for pytest"

    other_gui = instrument_view(_slot_public(holder=_client("MetriDeck", 5, "gui"), since=SINCE), ME)
    assert other_gui.color == "amber" and other_gui.can_use_scope is True and other_gui.reason is None

    for state in ("closed", "open"):                              # idle-closed, and open with nobody holding
        free = instrument_view(_slot_public(state=state), ME)
        assert (free.color, free.text) == ("green", "Free")
        assert free.can_use_scope is True and free.reason is None and free.holder is None


def _engine(controller: str | None, name: str = "", pid: int = 0) -> dict:
    return {"outputs": {"controller": controller, "controller_name": name, "controller_pid": pid, "epoch": 3}}


def test_the_program_in_control_of_a_supply_is_shown_but_does_not_stop_reading():
    shown = instrument_view({**_slot_public(state="open"), **_engine("script#1", "script", 4120)}, ME)
    assert (shown.color, shown.text) == ("amber", "Controlled by script (PID 4120)")
    assert shown.holder is None and shown.can_use_scope is True

    mine = instrument_view({**_slot_public(state="open"), **_engine("MetriDeck#2", "MetriDeck", ME)}, ME)
    assert (mine.color, mine.text) == ("green", "Free")
    free = instrument_view({**_slot_public(state="open"), **_engine(None)}, ME)
    assert (free.color, free.text) == ("green", "Free")


def test_a_supply_that_a_safe_state_has_locked_is_not_free():
    entry = {**_slot_public(state="open"), "outputs": {**_engine(None)["outputs"], "latched": True}}
    locked = instrument_view(entry, ME)
    assert (locked.color, locked.text, locked.can_use_scope) == ("amber", "Locked by a Safe State", True)
    entry["outputs"]["latched"] = False
    assert instrument_view(entry, ME).text == "Free"


def _board(**values):
    """A board that is connected, as its controller sees it."""
    return dataclasses.replace(Rig().io.view(), **{"contact": "open", **values})


def _wrong(seconds_ago: float) -> ErrorEntry:
    at = NOW - seconds_ago
    return ErrorEntry(at, "fan", "", "FAN 140", "ERR", "the board said: out of range", 1, at)


@pytest.mark.parametrize("values,colour,words", [
    ({}, "green", "connected"),
    ({"controller": "a#1", "controller_name": "ripple_test.py", "controller_pid": 4120}, "green",
     "connected, controlled by ripple_test.py"),
    ({"controller": "a#1", "controller_name": "MetriDeck", "controller_pid": 4120}, "green",
     "connected, controlled by another MetriDeck window"),
    ({"controller": "a#1", "controller_name": "MetriDeck", "controller_pid": ME}, "green", "connected"),
    ({"contact": "closed"}, "grey", "not connected"),
    ({"contact": "lost", "lost_since": SINCE}, "red", "no contact since 14:32:05"),
    ({"contact": "lost", "lost_since": SINCE, "lock": Lock("MetriDeck", SINCE)}, "red", "no contact since 14:32:05"),
    ({"lock": Lock("ripple_test.py", SINCE)}, "amber", "locked by the Safe State of ripple_test.py at 14:32:05"),
    ({"contact": "closed", "lock": Lock("MetriDeck", SINCE)}, "amber", "locked by the Safe State of MetriDeck at 14:32:05"),
    ({"last_error": _wrong(5)}, "amber", "has an error"),
    ({"last_error": _wrong(120)}, "green", "connected")])
def test_how_a_board_is(monkeypatch, values, colour, words):
    monkeypatch.setattr(time, "localtime", time.gmtime)
    monkeypatch.setattr(time, "time", lambda: NOW)
    assert board_view(_board(**values), ME) == (colour, words)


def test_a_board_that_nobody_knows_about_or_that_cannot_be_used():
    assert board_view(None, ME) == ("grey", "not connected")
    assert board_view(None, ME, "line 12: send is missing") == \
        ("red", "its description file cannot be used: line 12: send is missing")


def test_a_board_among_the_instruments():
    board = _board(lock=Lock("MetriDeck", SINCE))
    entry = {**_slot_public(state="open"), "io": to_wire(board)}
    assert board_of(entry) == board
    shown = instrument_view(entry, ME)
    assert shown.color == "amber" and shown.text.startswith("locked by the Safe State of MetriDeck at ")
    assert instrument_view({**entry, "retiring": True}, ME).text == "Being removed"
    assert board_of(None) is None and board_of(_slot_public()) is None and board_of({"io": {"contact": "open"}}) is None


def test_hantek_free_reads_free():
    assert view({"holder": None, "usb": "ok", "clients": []}, 1).text == "Free"
