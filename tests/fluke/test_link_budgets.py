"""The client's watchdog for each meter operation of the service outlasts the link's own bounded recovery.

A caller must not be dropped while the service is still recovering normally, and one abort may drain for up to a
minute. Each test runs a slow but bounded path of the real link on a simulated meter, in simulated time (the
clock of test_link.py), and compares how long it took with the budget `ServiceFlukeLink` gives that request.
The slot's part is run too: it opens the link before the op, and closes a lost one after it."""
import time

import pytest

from metrideck.errors import ScopeTimeout
from metrideck.instruments.fluke import link as link_module
from metrideck.instruments.fluke import remote
from metrideck.instruments.fluke.link import Reply, SerialLink, worst_case_s
from metrideck.instruments.fluke.sim123 import FakeFluke123Port

from . import test_link

clock = test_link.clock                      # its simulated time, autouse here too

DRAIN_S = 59.0          # just inside the longest a single abort drains


class SlowPort(FakeFluke123Port):
    """A read that gets nothing takes its whole timeout. After an ESC for which `drains` still has an entry,
    the line stays busy for that long (what an abandoned transfer does: the meter finishes sending it)."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.drains: list[float] = []
        self.deaf_to: set[str] = set()          # commands that are never heard
        self._busy_until = 0.0

    def _stop(self):
        super()._stop()
        if self.drains:
            self._busy_until = time.monotonic() + self.drains.pop(0)

    def _command(self, line):
        if line not in self.deaf_to:
            super()._command(line)

    def read(self, size=1):
        left = self._busy_until - time.monotonic()
        if left > 0:
            time.sleep(min(left, self.timeout, 0.5))
            return b"x"
        data = super().read(size)
        if not data:
            time.sleep(self.timeout)
        return data

    def read_until(self, expected=b"\r", size=None):
        data = super().read_until(expected, size)
        if not data:
            time.sleep(self.timeout)
        return data


def open_link(port) -> SerialLink:
    def open_port(*args, **kwargs):
        port.is_open, port.baudrate = True, 1200
        return port

    link = SerialLink("COM6", open_port=open_port)
    link.open()
    return link


def took(clock, job) -> float:
    started = clock.now
    job()
    return clock.now - started


def failing(clock, link, op) -> float:
    """How long a failing op takes, with the slot's close of a link it has lost."""
    def job():
        with pytest.raises(ScopeTimeout):
            op()
        if link.lost:
            link.close()

    return took(clock, job)


def test_an_exchange_whose_every_try_drains_a_long_reply_is_waited_for(clock):
    port = SlowPort()
    link = open_link(port)
    port.deaf_to, port.drains = {"IS"}, [DRAIN_S] * 4
    elapsed = failing(clock, link, lambda: link.exchange("IS", Reply.LINE, retry_rejected=True))
    assert elapsed > 4 * DRAIN_S                    # four tries, each ended by a long drain
    assert elapsed <= remote.exchange_budget_s(Reply.LINE)


def test_a_slow_open_is_waited_for(clock):
    """An earlier session died during a screen transfer: the first ESC of the open waits it out."""
    port = SlowPort()
    port.drains = [DRAIN_S]
    elapsed = took(clock, lambda: open_link(port))
    assert elapsed > DRAIN_S and elapsed <= remote.IDENTITY_BUDGET_S


@pytest.mark.parametrize("command", ["RI", "DS"])
def test_a_settle_command_that_ends_in_a_lost_link_is_waited_for(clock, command):
    port = SlowPort()

    def job():
        link = open_link(port)
        port.deaf_to, port.drains = {command, "ID"}, [DRAIN_S]
        failing(clock, link, lambda: link.settle_command(command))
        assert not port.is_open

    elapsed = took(clock, job)
    assert elapsed > DRAIN_S + 10
    assert elapsed <= remote.SETTLE_COMMAND_BUDGET_S


def test_a_setup_block_that_ends_in_a_lost_link_is_waited_for(clock):
    port = SlowPort()

    def job():
        link = open_link(port)
        port.deaf_to, port.drains = {"PS", "ID"}, [DRAIN_S, DRAIN_S]
        failing(clock, link, lambda: link.program_setup(port.setup))

    elapsed = took(clock, job)
    assert elapsed > 2 * DRAIN_S and elapsed <= remote.PROGRAM_SETUP_BUDGET_S


def test_a_resync_that_ends_in_a_lost_link_is_waited_for(clock):
    port = SlowPort()

    def job():
        link = open_link(port)
        port.deaf_to, port.drains = {"ID"}, [DRAIN_S]
        failing(clock, link, link.resync)
        assert not port.is_open

    elapsed = took(clock, job)
    assert elapsed > DRAIN_S and elapsed <= remote.RESYNC_BUDGET_S


def test_a_power_off_that_goes_unanswered_is_waited_for(clock):
    port = SlowPort()

    def job():
        link = open_link(port)
        port.deaf_to, port.drains = {"GD"}, [DRAIN_S]
        failing(clock, link, link.power_off)
        link.close()

    elapsed = took(clock, job)
    assert elapsed > DRAIN_S and elapsed <= remote.POWER_OFF_BUDGET_S


@pytest.mark.parametrize("reply, timeout_s, deadline", [
    (Reply.LINE, None, 10), (Reply.SCREEN, None, 60), (Reply.BLOCKS, None, 10), (Reply.ACK, 30, 30)])
def test_the_budget_of_an_exchange_covers_each_try_and_its_drain_and_the_open(reply, timeout_s, deadline):
    tries = 1 + len(link_module._RETRY_PAUSES_S)
    least = tries * (deadline + link_module._ABORT_LIMIT_S) + link_module.session_allowance_s()
    assert worst_case_s(reply, timeout_s) >= least
    assert remote.exchange_budget_s(reply, timeout_s) == worst_case_s(reply, timeout_s)


def test_the_budgets_follow_the_links_constants(monkeypatch):
    before = worst_case_s(Reply.LINE)
    monkeypatch.setattr(link_module, "_ABORT_LIMIT_S", link_module._ABORT_LIMIT_S + 1)
    assert worst_case_s(Reply.LINE) >= before + 5           # each of the tries, and the open
