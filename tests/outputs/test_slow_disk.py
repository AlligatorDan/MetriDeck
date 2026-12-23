"""A disk that hangs (or a slow one) does not hold up what switches off (thirteenth review, Z7).

What a restarted service must know is written down before an ON or a setting goes out, and before anybody is told what
became of a change. All of that waits for the disk, unless something that switches off is waiting behind it: then an
ON or a setting is not sent, and an answer comes once it is on record, while the OFF goes ahead."""
from __future__ import annotations

import threading
import time

import pytest

from metrideck.errors import DsoError, Interrupted, WaitsForItself
from metrideck.outputs import engine as engine_module

from .test_acknowledged import Raw
from .test_control_and_ends import _catch

ON1, OFF1, ON2, OFF2 = "OUTPut CH1,ON", "OUTPut CH1,OFF", "OUTPut CH2,ON", "OUTPut CH2,OFF"
SOON = 2.0          # s: much longer than an OFF may take to go out, and much shorter than the disk hangs


class Disk(Raw):
    """A supply whose record is on a disk that can hang."""

    def __init__(self) -> None:
        super().__init__()
        self.hangs, self.writing, self.at = threading.Event(), threading.Event(), {}
        self.free = threading.Event()
        self.free.set()
        self.fails: Exception | None = None
        self.engine._on_state = self._write
        self.sim.hook = lambda cmd, _conn: self.at.setdefault(cmd, time.perf_counter())
        self.threads: list[threading.Thread] = []

    def _write(self, records, _latch) -> None:
        if not self.free.is_set():
            self.writing.set()
            assert self.free.wait(20)
        if self.fails is not None:
            raise self.fails
        self.records.append(records)

    def hang(self) -> None:
        self.at.clear()
        self.writing.clear()
        self.free.clear()

    def runs(self, fn) -> list:
        """`fn` on a thread of its own; what became of it."""
        out: list = []
        t = threading.Thread(target=lambda: out.append(_catch(fn)), daemon=True)
        self.threads.append(t)
        t.start()
        return out

    def goes_out(self, cmd: str, within: float = SOON) -> bool:
        end = time.perf_counter() + within
        while time.perf_counter() < end:
            if cmd in self.at:
                return True
            time.sleep(0.005)
        return False

    def join(self) -> None:
        for t in self.threads:
            t.join(10)
            assert not t.is_alive()

    def close(self) -> None:
        self.free.set()
        self.join()
        self.engine.close()


@pytest.fixture
def disk():
    b = Disk()
    yield b
    b.close()


def _both_on(b: Disk) -> str:
    a = b.session("A")
    for ch in ("CH1", "CH2"):
        b.told(a, b.apply(a, ch, on=True))
    return a


# ---- it does not hold up an OFF ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("what", ["safe-state", "off", "end"])
def test_a_second_off_does_not_wait_for_the_record_of_the_first(disk, what):
    a = _both_on(disk)
    x, y = disk.session("X"), disk.session("Y")
    disk.hang()
    first = disk.runs(lambda: disk.engine.apply(x, None, "CH1", on=False))
    assert disk.goes_out(OFF1) and disk.writing.is_set()
    time.sleep(0.05)
    second = disk.runs({"safe-state": lambda: disk.engine.safe_state(y),
                        "off": lambda: disk.engine.apply(y, None, "CH2", on=False),
                        "end": lambda: disk.engine.end_session(a, clean=False)}[what])
    assert disk.goes_out(OFF2) and not disk.sim.is_on("CH2")
    assert not first and not second, "nobody is told before it is on record"
    disk.free.set()
    disk.join()
    assert not isinstance(first[0], Exception) and not isinstance(second[0], Exception)
    assert disk.records[-1] == [] or [r["channel"] for r in disk.records[-1]] == ["CH3"]


def test_nor_for_the_record_of_an_on(disk):
    """Which is not sent then: its record could be anything."""
    a, y = disk.session("A"), disk.session("Y")
    disk.told(a, disk.apply(a, "CH1", on=True))
    disk.hang()
    on = disk.runs(lambda: disk.apply(a, "CH2", on=True))
    assert disk.writing.wait(SOON)
    disk.runs(lambda: disk.engine.safe_state(y))
    assert disk.goes_out(OFF1) and not disk.sim.is_on("CH1")
    disk.free.set()
    disk.join()
    assert isinstance(on[0], Interrupted) and ON2 not in disk.at and not disk.sim.is_on("CH2")
    assert "CH2" not in [r["channel"] for r in disk.records[-1]]


def test_nor_for_that_of_a_setting(disk):
    a, y = disk.session("A"), disk.session("Y")
    disk.told(a, disk.apply(a, "CH1", on=True))
    disk.hang()
    setting = disk.runs(lambda: disk.apply(a, "CH1", volts=9))
    assert disk.writing.wait(SOON)
    disk.runs(lambda: disk.engine.apply(y, None, "CH1", on=False))
    assert disk.goes_out(OFF1) and not disk.sim.is_on("CH1")
    disk.free.set()
    disk.join()
    assert isinstance(setting[0], Interrupted) and disk.sim.setting("CH1")[0] != 9
    assert disk.records[-1] == []


def test_a_disk_that_has_been_hanging_for_long_costs_an_off_no_more_than_one_wait(disk, monkeypatch):
    """The OFF's own record is waited for a moment. Not once more for whatever was being written before."""
    monkeypatch.setattr(engine_module, "_RECORD_FIRST_S", 0.5)
    a, y = disk.session("A"), disk.session("Y")
    disk.told(a, disk.apply(a, "CH1", on=True))
    disk.hang()
    disk.runs(lambda: disk.apply(a, "CH2", on=True))
    assert disk.writing.wait(SOON)
    time.sleep(0.6)
    asked = time.perf_counter()
    disk.runs(lambda: disk.engine.safe_state(y))
    assert disk.goes_out(OFF1) and disk.at[OFF1] - asked < 0.9


# ---- everything else does wait for it ---------------------------------------------------------------------------------
def test_an_on_waits_for_its_record_if_nothing_is_to_go_off(disk):
    a = disk.session("A")
    disk.hang()
    on = disk.runs(lambda: disk.apply(a, "CH1", on=True))
    assert disk.writing.wait(SOON)
    time.sleep(2 * engine_module._RECORD_FIRST_S)
    assert not on and ON1 not in disk.at
    disk.free.set()
    disk.join()
    assert not isinstance(on[0], Exception) and disk.sim.is_on("CH1")


def test_a_write_that_fails_in_the_end_is_said_with_the_result(disk):
    a = _both_on(disk)
    x, y = disk.session("X"), disk.session("Y")
    disk.hang()
    stop = disk.runs(lambda: disk.engine.safe_state(x))
    assert disk.goes_out(OFF1)
    disk.runs(lambda: disk.engine.apply(y, None, "CH2", on=False))
    time.sleep(0.6)                                     # (the executor has gone on by then)
    disk.fails = OSError("disk full")
    disk.free.set()
    disk.join()
    assert "disk full" in stop[0].record_error and "disk full" in disk.engine.view().error
    assert isinstance(_catch(lambda: disk.apply(a, "CH1", on=True)), DsoError)
    disk.fails = None


def test_what_is_on_record_in_the_end_is_how_it_is(disk):
    """However many things happened while it hung: an older state never replaces a newer one."""
    a = _both_on(disk)
    x = disk.session("X")
    disk.hang()
    for ch in ("CH1", "CH2", "CH1"):
        disk.runs(lambda ch=ch: disk.engine.apply(x, None, ch, on=False))
        time.sleep(0.1)
    assert disk.goes_out(OFF2)
    disk.free.set()
    disk.join()
    assert disk.records[-1] == []
    disk.told(a, disk.engine.apply(a, disk.engine.auth(a), "CH1", on=True, renew=True))
    assert [(r["channel"], r["needs_off"]) for r in disk.records[-1]] == [("CH1", False)]


# ---- the thread that writes ---------------------------------------------------------------------------------------------
def test_an_engine_has_not_stopped_before_its_last_write_has(disk):
    """Or an older record would land after the next engine's."""
    _both_on(disk)
    x, y = disk.session("X"), disk.session("Y")
    disk.hang()
    disk.runs(lambda: disk.engine.apply(x, None, "CH1", on=False))
    assert disk.goes_out(OFF1)
    disk.runs(lambda: disk.engine.apply(y, None, "CH2", on=False))
    assert disk.goes_out(OFF2)
    assert disk.engine.close(timeout=0.5) is False
    disk.free.set()
    disk.join()
    assert disk.engine.close(timeout=5) is True
    count = len(disk.records)
    time.sleep(0.05)
    assert len(disk.records) == count


def test_a_listener_told_by_it_cannot_wait_for_the_engine_either(disk):
    _both_on(disk)
    x, y = disk.session("X"), disk.session("Y")
    got: list = []

    def listener(_status) -> None:
        if threading.current_thread() is disk.engine._writer and not got:
            got.append(_catch(lambda: disk.engine.status(x)))
            got.append(_catch(lambda: disk.engine.submit_status(x).result(5)))
            got.append(disk.engine.in_callback())
    disk.engine.add_listener(listener)
    disk.hang()
    disk.runs(lambda: disk.engine.apply(x, None, "CH1", on=False))
    assert disk.goes_out(OFF1)
    disk.runs(lambda: disk.engine.apply(y, None, "CH2", on=False))
    assert disk.goes_out(OFF2)
    disk.free.set()
    disk.join()
    assert [type(g) for g in got] == [WaitsForItself, WaitsForItself, bool] and got[2]


def test_an_on_waits_for_its_record_if_only_a_read_is_waiting_behind_it(disk, monkeypatch):
    monkeypatch.setattr(engine_module, "_RECORD_FIRST_S", 0.05)
    a, poll = disk.session("A"), disk.session("poll")
    disk.hang()
    on = disk.runs(lambda: disk.told(a, disk.apply(a, "CH1", on=True)))
    assert disk.writing.wait(SOON)
    read = disk.engine.submit_status(poll)
    time.sleep(0.3)
    assert not on and ON1 not in disk.at
    disk.free.set()
    disk.join()
    read.result(5)
    assert not isinstance(on[0], Exception) and disk.sim.is_on("CH1")
