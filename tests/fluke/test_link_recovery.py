"""What the link says about itself after a failed baud recovery: `lost` (the meter's speed is not known, so only
a new session can be trusted) and `unrestored` (why `close()` could not confirm the meter back at 1200 baud).

The simulated 123 of test_link.py, in simulated time."""
import logging

import pytest

from metrideck.errors import ScopeTimeout
from metrideck.instruments.fluke.link import Reply
from metrideck.instruments.fluke.sim123 import _Rejected, fake_link

from . import test_link

clock = test_link.clock                      # its simulated time, autouse here too


def refuse_pc_1200(port) -> None:
    """The meter answers, and refuses every `PC 1200` with acknowledge 2."""
    execute = port._execute

    def refusing(name, argument):
        if (name, argument) == ("PC", "1200"):
            raise _Rejected(2, 0)
        return execute(name, argument)

    port._execute = refusing


def lose_the_resync_id(link) -> None:
    """RI, then a resync that finds nothing: the one `ID` at the meter's own speed is not heard."""
    link._port.lose_cr_of_next = "ID"
    with pytest.raises(ScopeTimeout, match="does not answer at any baud rate"):
        link.settle_command("RI")


# ---- lost ---------------------------------------------------------------------------------------------

def test_a_healthy_link_is_not_lost():
    link = fake_link()
    assert not link.lost
    link.exchange("IS", Reply.LINE)
    link.settle_command("RI")
    assert not link.lost
    link.close()
    assert not link.lost and link.unrestored is None


def test_a_resync_that_finds_nothing_leaves_the_link_lost_and_close_still_finds_the_meter():
    link = fake_link()
    port = link._port
    lose_the_resync_id(link)
    assert (port.meter_baud, port.baudrate) == (19200, 1200)        # host and meter no longer agree
    assert link.lost
    link.close()
    assert port.meter_baud == 1200 and not port.is_open and link.unrestored is None


def test_a_failure_the_link_recovers_from_does_not_lose_it():
    link = fake_link(reset_resets_baud=True)
    port = link._port
    port.drop_ack_after_baud_change = True                  # the resync's PC 19200 goes unanswered
    with pytest.raises(ScopeTimeout):
        link.settle_command("RI")
    assert not link.lost and port.meter_baud == port.baudrate == 1200
    assert link.exchange("IS", Reply.LINE) == b"13416"
    link.close()


# ---- close and 1200 baud ----------------------------------------------------------------------------------

def test_close_asks_once_more_when_pc_1200_is_refused():
    link = fake_link()
    port = link._port
    port.reject_next = [2]                                  # not one of the refusals that are retried as usual
    escapes = port.escapes
    link.close()
    assert port.meter_baud == 1200 and not port.is_open and link.unrestored is None
    assert port.log[-4:] == ["PC 1200", "ST", "PC 1200", "IS"] and port.escapes > escapes


def test_close_says_when_1200_cannot_be_confirmed_after_one_more_try(caplog):
    link = fake_link()
    port = link._port
    refuse_pc_1200(port)
    with caplog.at_level(logging.WARNING, logger="metrideck.instruments.fluke.link"):
        link.close()
    assert not port.is_open and port.meter_baud == 19200
    assert port.log.count("PC 1200") == 2                   # the restore, and one recovery: no more
    assert "PC 1200 rejected" in link.unrestored and "1200 baud" in caplog.text


def test_close_says_when_the_recovery_of_a_lost_link_cannot_switch_the_meter():
    """`_recover` finds the meter and only logs that it could not move it: that is no confirmation."""
    link = fake_link()
    port = link._port
    lose_the_resync_id(link)
    refuse_pc_1200(port)
    link.close()
    assert not port.is_open and port.meter_baud == 19200 and link.unrestored
    assert port.log.count("PC 1200") == 2


def test_close_gives_a_silent_meter_no_second_recovery(monkeypatch):
    link = fake_link()
    port = link._port
    port.meter_baud = 2400                                  # unplugged, as far as the host can tell
    recoveries, recover = [], link._recover
    monkeypatch.setattr(link, "_recover", lambda: recoveries.append(1) or recover())
    link.close()
    assert not port.is_open and link.unrestored and recoveries == [1]


def test_close_after_power_off_says_nothing_to_the_meter():
    link = fake_link()
    port = link._port
    link.power_off()
    writes = list(port.writes)
    link.close()
    assert port.writes == writes and link.unrestored is None and not port.is_open
