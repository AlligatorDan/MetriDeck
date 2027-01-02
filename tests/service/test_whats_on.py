"""What is on at the bench, in words, from the status of the service."""
import pytest

from metrideck.service.whats_on import OnNow, what_is_on


def one(kind: str, **out) -> list[tuple[str, bool]]:
    found = what_is_on({"instruments": {"it": {kind: {"outputs": [{"channel": "CH1", **out}]}}}})
    assert all(f.instrument == "it" and f.text.startswith("it CH1 ") for f in found)
    return [(f.text.removeprefix("it CH1 "), f.sure) for f in found]


@pytest.mark.parametrize("out, wanted", [
    ({"state": "off"}, []),
    ({"state": "unknown"}, []),                         # nothing has been switched on or read
    ({"state": "off", "last_command": False, "responsible": "a.py"}, []),
    ({"state": "on"}, [("is on", True)]),
    ({"state": "on", "responsible": "a.py", "p_meas": 12.0}, [("is on (set by a.py)", True)]),
    ({"state": "on", "needs_off": True}, [("is on", True)]),
    ({"state": "unknown", "last_command": True}, [("may be on", False)]),
    ({"state": "unknown", "uncertain": True}, [("may be on", False)]),
    ({"state": "off", "needs_off": True}, [("may be on", False)]),
])
def test_a_supply_or_load(out, wanted):
    assert one("outputs", **out) == wanted


@pytest.mark.parametrize("out, wanted", [
    ({"state": "safe", "value": "open"}, []),
    ({"state": "sent", "asked": "open"}, []),
    ({"state": "unknown"}, []),
    ({"state": "away", "value": "closed", "asked": "closed"}, [("is at closed, not at open", True)]),
    ({"state": "away", "value": "closed", "responsible": "a.py"}, [("is at closed, not at open (set by a.py)", True)]),
    ({"state": "away", "value": None}, [("may not be at its safe value", False)]),
    ({"state": "sent", "asked": "closed"}, [("was told closed, and cannot report itself", False)]),
    ({"state": "unknown", "asked": "closed"}, [("may be at closed", False)]),
    ({"state": "unknown", "on_record": True}, [("may not be at its safe value", False)]),
])
def test_an_output_of_a_board(out, wanted):
    assert one("io", safe="open", **out) == wanted


def test_numbers_have_their_unit():
    assert one("io", state="away", value=0.0, safe=100.0, unit="%") == [("is at 0 %, not at 100 %", True)]


def test_a_board_that_is_no_longer_in_the_list():
    status = {"instruments": {"hantek": {"usb": "open"}}, "io_left": [{"model": "relays", "endpoint": "COM7", "outputs": ["r1"]}]}
    assert what_is_on(status) == [OnNow("relays on COM7", "relays on COM7 r1 may not be safe", False)]


@pytest.mark.parametrize("status", [None, {}, {"instruments": {}}])
def test_no_service(status):
    assert what_is_on(status) == []
