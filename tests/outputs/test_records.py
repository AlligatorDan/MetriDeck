"""What the engine leaves for a restarted service: written before an ON can arrive, in order, the newest last, cleared
once off, and acted on only against the same instrument. A result is given only once it is on record.

That waits for the disk, unless something that switches off is waiting behind it: then an ON or a setting is not sent,
and an answer comes once it is on record, while the OFF goes ahead."""
from __future__ import annotations

import json
import threading
import time

import pytest

from metrideck.errors import ControlDenied, DsoError, Interrupted, UncertainExecution, WaitsForItself
from metrideck.outputs import engine as engine_module
from metrideck.outputs.records import OBLIGATIONS_FILE, ObligationStore, record_key

from .rig import OFF1, OFF2, ON1, ON2, STATE, SUPPLY, Gate, Raw, caught, in_thread, land_late

RECORD = [{"channel": "CH1", "session": "A", "pid": 1, "needs_off": False, "uncertain": False}]
UNIT = {"model": "m", "endpoint": "e", "identity": "X,Y,Z,1"}
LATCH = {"revision": 2, "pending": False, "by": "panel"}


# ---- the file -------------------------------------------------------------------------------------------------------
def test_what_is_saved_loads_back_until_there_is_nothing_left_of_it(tmp_path):
    store = ObligationStore(tmp_path)
    key = record_key(SUPPLY, "TCP://Host:5025 ")
    assert key == "siglent-spd3303x@tcp://host:5025"
    store.save_state(key, records=RECORD, latch=LATCH, **UNIT)
    assert store.load(key) == {**UNIT, "records": RECORD, "latch": LATCH}
    store.save_state(key, records=[], latch=LATCH, **UNIT)
    assert (store.load(key)["records"], store.load(key)["latch"]) == ([], LATCH)
    store.save_state(key, records=[], latch=None, **UNIT)
    assert store.load(key) is None and json.loads((tmp_path / OBLIGATIONS_FILE).read_text("utf-8")) == {}


def test_other_instruments_records_are_kept(tmp_path):
    store = ObligationStore(tmp_path)
    for key, records in (("a", RECORD), ("b", RECORD), ("a", [])):
        store.save_state(key, records=records, latch=None, **UNIT)
    assert store.load("a") is None and store.load("b")["records"] == RECORD


def test_a_corrupt_file_is_set_aside_not_acted_on(tmp_path):
    (tmp_path / OBLIGATIONS_FILE).write_text("{not json", "utf-8")
    store = ObligationStore(tmp_path)
    assert store.load("a") is None
    assert (tmp_path / "outputs-obligations.corrupt").exists()
    store.save_state("a", records=RECORD, latch=None, **UNIT)
    assert store.load("a")["records"] == RECORD


DAMAGED = [b"{not json", b"", b"\x00" * 40, b"\xff\xfe{}", b"[1, 2]"]


@pytest.mark.parametrize("damaged", DAMAGED)
def test_after_a_damaged_file_every_listed_instrument_is_locked_until_it_is_enabled_again(tmp_path, damaged):
    (tmp_path / OBLIGATIONS_FILE).write_bytes(damaged)
    a, b = record_key("m", "e"), record_key("m", "f")

    def store() -> ObligationStore:                     # (each time another service)
        return ObligationStore(tmp_path, listed=lambda: [("m", "e"), ("m", "f")])
    for entry in (store().load(a), store().load(b)):
        assert entry["records"] == [] and not entry["latch"]["pending"] and "damaged" in entry["latch"]["by"]
    assert (tmp_path / "outputs-obligations.corrupt").read_bytes() == damaged
    store().save_state(a, records=[], latch=None, **UNIT)
    assert store().load(a) is None and store().load(b)["latch"]


def test_a_damaged_file_stays_until_the_locks_can_be_written(tmp_path, monkeypatch):
    (tmp_path / OBLIGATIONS_FILE).write_bytes(b"{")
    store = ObligationStore(tmp_path, listed=lambda: [("m", "e")])
    with monkeypatch.context() as full:
        full.setattr(store, "_write", caught_disk_full)
        assert store.load("m@e")["latch"]
        assert (tmp_path / OBLIGATIONS_FILE).read_bytes() == b"{"
        with pytest.raises(OSError, match="disk full"):         # nor is it enabled then
            store.save_state("m@e", records=[], latch=None, **UNIT)
    assert store.load("m@e")["latch"] and (tmp_path / OBLIGATIONS_FILE).read_bytes() != b"{"


def caught_disk_full(_data) -> None:
    raise OSError("disk full")


@pytest.mark.parametrize("damaged", DAMAGED)
def test_another_program_only_looks_at_a_damaged_file(tmp_path, damaged):
    """Or the service would never learn of it."""
    (tmp_path / OBLIGATIONS_FILE).write_bytes(damaged)
    with pytest.raises(OSError, match="damaged"):
        ObligationStore(tmp_path).look()
    assert [f.name for f in tmp_path.iterdir()] == [OBLIGATIONS_FILE]
    assert (tmp_path / OBLIGATIONS_FILE).read_bytes() == damaged


# ---- an ON is on record before it goes out --------------------------------------------------------------------------
def _record_at(b, cmd: str) -> list:
    """What is on record each time `cmd` reaches the instrument."""
    seen: list = []
    b.sim.hook = lambda got, _conn: seen.append(b.records[-1]) if got == cmd else None
    return seen


def test_an_on_that_may_be_on_its_way_is_on_record_until_it_is_off(bench):
    seen, s = _record_at(bench, ON1), bench.session("A")
    bench.on(s)
    (before,), (after,) = seen[0], bench.records[-1]
    assert (before["channel"], before["session"], before["uncertain"]) == ("CH1", "A", True)
    assert after["uncertain"] is False                  # once it was seen to land
    bench.off(s)
    assert bench.records[-1] == []


def test_an_on_is_not_sent_while_its_record_cannot_be_written(bench):
    full = [OSError("disk full")]

    def record(records, latch):
        if full:
            raise full.pop()
        bench.record(records, latch)
    bench.engine._on_state = record
    s = bench.session("A")
    with pytest.raises(OSError, match="disk full"):
        bench.on(s)
    assert bench.writes(ON1) == 0 and not bench.sim.is_on("CH1")
    seen = _record_at(bench, ON1)
    bench.on(s)                                 # the record is written this time, then the ON goes out
    assert bench.sim.is_on("CH1") and [r["channel"] for r in seen[0]] == ["CH1"]


# ---- so is an OFF ---------------------------------------------------------------------------------------------------
@pytest.fixture
def left_on(raw):
    """CH1 was left on by a program that has closed: nobody answers for it, and nothing is on record."""
    a = raw.session("A")
    raw.told(a, raw.on(a))
    raw.engine.end_session(a, clean=True)
    assert raw.sim.is_on("CH1") and raw.records[-1] == []
    return raw


def test_an_off_of_an_output_nobody_answers_for_is_on_record_before_it_goes_out(left_on):
    seen = _record_at(left_on, OFF1)
    left_on.off(left_on.session("B"))
    assert [(r["channel"], r["needs_off"]) for r in seen[0]] == [("CH1", True)]
    assert left_on.records[-1] == []


@pytest.mark.parametrize("what", ["off", "safe-state"])
def test_also_where_writing_the_record_takes_a_moment(left_on, monkeypatch, what):
    monkeypatch.setattr(engine_module, "_RECORD_FIRST_S", 30.0)
    b, steps = left_on.session("B"), []
    left_on.sim.hook = lambda cmd, _conn: steps.append("OFF") if cmd == OFF1 else None

    def slowly(_records, _latch) -> None:
        time.sleep(0.1)
        steps.append("on record")
    left_on.engine._on_state = slowly
    left_on.off(b) if what == "off" else left_on.engine.safe_state(b)
    assert steps[:2] == ["on record", "OFF"]


def test_so_a_service_that_dies_before_it_is_confirmed_switches_it_off_when_it_is_back(left_on):
    left_on.sim.ignore(OFF1)
    seen = _record_at(left_on, STATE)
    left_on.off(left_on.session("B"))
    left_on.sim.press("CH1", True)                      # (as it was then: the OFF had been ignored)
    with left_on.restarted(seen[0]) as back:
        back.status(back.open_session("observer", pid=1))
        assert not left_on.sim.is_on("CH1")


def test_a_safe_state_is_on_record_before_its_first_off_goes_out(raw):
    at_off: list = []
    raw.at(OFF1, lambda: at_off.append(raw.latches[-1]))
    raw.engine.safe_state(raw.session())
    assert at_off[0]["pending"]


@pytest.mark.parametrize("what", ["off", "safe-state"])
def test_a_record_that_takes_long_does_not_hold_it_up(left_on, what):
    """It goes out a moment later all the same; only its outcome is told once it is on record."""
    b, gone = left_on.session("B"), threading.Event()
    left_on.at(OFF1, gone.set)
    gate = Gate(left_on, lambda *_: True).held(
        lambda: left_on.off(b) if what == "off" else left_on.engine.safe_state(b))
    assert gone.wait(3)
    gate.thread.join(0.3)
    assert gate.thread.is_alive()
    assert not isinstance(gate.let_go(), Exception) and not left_on.sim.is_on("CH1")


# ---- an end is done once it is on record ----------------------------------------------------------------------------
def test_a_clean_end_returns_once_it_is_on_record(bench):
    a = bench.session("A")
    bench.on(a)
    gate = Gate(bench, lambda records, _latch: records == []).held(lambda: bench.engine.end_session(a, clean=True))
    gate.thread.join(0.3)
    assert gate.thread.is_alive(), "the end was reported before it was on record"
    assert gate.let_go() == []


def test_a_clean_end_that_could_not_be_recorded_says_so(bench):
    a = bench.session("A")
    bench.on(a)

    def full(records, _latch):
        if records == []:
            raise OSError("disk full")
    bench.engine._on_state = full
    with pytest.raises(DsoError, match="disk full"):
        bench.engine.end_session(a, clean=True)


# ---- a restarted service --------------------------------------------------------------------------------------------
def test_a_restarted_service_switches_off_what_was_left_on_and_then_lets_programs_change_it(bench):
    bench.on(bench.session("A"))
    with bench.restarted(**bench.dies()) as engine:         # (the supply stays on)
        engine.status(engine.open_session("probe"))         # after the recovery job, which goes first
        assert not bench.sim.is_on("CH1")
        assert engine.view().blocked is None
        b = engine.open_session("B")
        engine.apply(b, engine.auth(b), "CH2", on=True)
        assert bench.writes(ON1) == 1                       # never sent again


def test_another_unit_at_the_address_is_left_alone_and_changes_stay_refused(bench):
    bench.on(bench.session("A"))
    left = bench.dies()
    bench.sim.replace_unit(serial="SIM-777")
    with bench.restarted(**left) as engine:
        status = engine.status(engine.open_session("probe"))
        assert bench.sim.is_on("CH1") and bench.writes(OFF1) == 0
        assert status.blocked and "CH1" in status.blocked
        b = engine.open_session("B")
        with pytest.raises(ControlDenied, match="restarted"):
            engine.apply(b, engine.auth(b), "CH2", on=True)


def test_a_safe_state_resolves_what_the_recovery_could_not(bench):
    bench.on(bench.session("A"))
    left = bench.dies()
    bench.sim.ignore(OFF1, count=4)
    with bench.restarted(**left) as engine:
        b = engine.open_session("B")
        assert engine.status(b).blocked
        stop = engine.safe_state(b)
        assert stop.results[0].outcome == "confirmed" and engine.view().blocked is None


def test_a_restarted_service_waits_out_an_on_that_was_on_its_way(bench):
    bench.sim.delay(ON1)
    bench.sim.fail(ON1, when="after", exc=OSError("cable"))
    with pytest.raises(UncertainExecution):
        bench.on(bench.session("A"))
    left = bench.dies()
    assert left["inherited"][0]["uncertain"]
    land_late(bench, 1.0)                                   # the ON arrives after the restart, inside the window
    with bench.restarted(**left) as engine:
        probe = engine.open_session("probe")
        engine.status(probe)
        bench.sim.run_delayed()
        assert not bench.sim.is_on("CH1")
        # it read OFF while an ON may have been on its way: a person confirms it, and only then is it free
        o = engine.view().output("CH1")
        assert o.contradicted and engine.view().blocked is not None
        engine.acknowledge_off(probe, "CH1", generation=o.off_generation)
        engine.status(probe)
        assert engine.view().blocked is None


def test_a_restart_with_only_a_setting_in_doubt_blocks_nothing_and_switches_nothing(bench):
    bench.sim.fail("CH1:VOLTage 30.0000", when="after", exc=OSError("cable"))
    with pytest.raises(DsoError):
        bench.apply(bench.session("A"), volts=30.0)
    left = bench.dies()
    assert [(r["channel"], r["settings_uncertain"]) for r in left["inherited"]] == [("CH1", True)]
    with bench.restarted(**left) as engine:
        assert engine.status(engine.open_session("probe")).blocked is None
        assert bench.writes(OFF1) == 0


# ---- a slow disk does not hold up an OFF ----------------------------------------------------------------------------
SOON = 2.0          # s: much longer than an OFF may take to go out, and much shorter than the disk hangs


class Disk(Raw):
    """A supply whose record is on a disk that can hang."""

    def __init__(self) -> None:
        super().__init__()
        self.writing, self.free, self.times = threading.Event(), threading.Event(), {}
        self.free.set()
        self.fails: Exception | None = None
        self.engine._on_state = self._write
        self.sim.hook = lambda cmd, _conn: self.times.setdefault(cmd, time.perf_counter())
        self.threads: list[threading.Thread] = []

    def _write(self, records, latch) -> None:
        if not self.free.is_set():
            self.writing.set()
            assert self.free.wait(20)
        if self.fails is not None:
            raise self.fails
        self.record(records, latch)

    def hang(self) -> None:
        self.times.clear()
        self.writing.clear()
        self.free.clear()

    def runs(self, fn) -> list:
        """`fn` on a thread of its own; what became of it."""
        t, out = in_thread(fn)
        self.threads.append(t)
        return out

    def goes_out(self, cmd: str, within: float = SOON) -> bool:
        end = time.perf_counter() + within
        while time.perf_counter() < end:
            if cmd in self.times:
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
        b.told(a, b.on(a, ch))
    return a


@pytest.mark.parametrize("what", ["safe-state", "off", "end"])
def test_a_second_off_does_not_wait_for_the_record_of_the_first(disk, what):
    a = _both_on(disk)
    x, y = disk.session("X"), disk.session("Y")
    disk.hang()
    first = disk.runs(lambda: disk.off(x))
    assert disk.goes_out(OFF1) and disk.writing.is_set()
    time.sleep(0.05)
    second = disk.runs({"safe-state": lambda: disk.engine.safe_state(y),
                        "off": lambda: disk.off(y, "CH2"),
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
    disk.told(a, disk.on(a, "CH1"))
    disk.hang()
    on = disk.runs(lambda: disk.on(a, "CH2"))
    assert disk.writing.wait(SOON)
    disk.runs(lambda: disk.engine.safe_state(y))
    assert disk.goes_out(OFF1) and not disk.sim.is_on("CH1")
    disk.free.set()
    disk.join()
    assert isinstance(on[0], Interrupted) and ON2 not in disk.times and not disk.sim.is_on("CH2")
    assert "CH2" not in [r["channel"] for r in disk.records[-1]]


def test_nor_for_that_of_a_setting(disk):
    a, y = disk.session("A"), disk.session("Y")
    disk.told(a, disk.on(a, "CH1"))
    disk.hang()
    setting = disk.runs(lambda: disk.apply(a, "CH1", volts=9))
    assert disk.writing.wait(SOON)
    disk.runs(lambda: disk.off(y))
    assert disk.goes_out(OFF1) and not disk.sim.is_on("CH1")
    disk.free.set()
    disk.join()
    assert isinstance(setting[0], Interrupted) and disk.sim.setting("CH1")[0] != 9
    assert disk.records[-1] == []


def test_a_disk_that_has_been_hanging_for_long_costs_an_off_no_more_than_one_wait(disk, monkeypatch):
    """The OFF's own record is waited for a moment. Not once more for whatever was being written before."""
    monkeypatch.setattr(engine_module, "_RECORD_FIRST_S", 0.5)
    a, y = disk.session("A"), disk.session("Y")
    disk.told(a, disk.on(a, "CH1"))
    disk.hang()
    disk.runs(lambda: disk.on(a, "CH2"))
    assert disk.writing.wait(SOON)
    time.sleep(0.6)
    asked = time.perf_counter()
    disk.runs(lambda: disk.engine.safe_state(y))
    assert disk.goes_out(OFF1) and disk.times[OFF1] - asked < 0.9


# ---- everything else does wait for it -------------------------------------------------------------------------------
def test_an_on_waits_for_its_record_if_nothing_is_to_go_off(disk):
    a = disk.session("A")
    disk.hang()
    on = disk.runs(lambda: disk.on(a, "CH1"))
    assert disk.writing.wait(SOON)
    time.sleep(2 * engine_module._RECORD_FIRST_S)
    assert not on and ON1 not in disk.times
    disk.free.set()
    disk.join()
    assert not isinstance(on[0], Exception) and disk.sim.is_on("CH1")


def test_an_on_waits_for_its_record_if_only_a_read_is_waiting_behind_it(disk, monkeypatch):
    monkeypatch.setattr(engine_module, "_RECORD_FIRST_S", 0.05)
    a, poll = disk.session("A"), disk.session("poll")
    disk.hang()
    on = disk.runs(lambda: disk.told(a, disk.on(a, "CH1")))
    assert disk.writing.wait(SOON)
    read = disk.engine.submit_status(poll)
    time.sleep(0.3)
    assert not on and ON1 not in disk.times
    disk.free.set()
    disk.join()
    read.result(5)
    assert not isinstance(on[0], Exception) and disk.sim.is_on("CH1")


def test_a_write_that_fails_in_the_end_is_said_with_the_result(disk):
    a = _both_on(disk)
    x, y = disk.session("X"), disk.session("Y")
    disk.hang()
    stop = disk.runs(lambda: disk.engine.safe_state(x))
    assert disk.goes_out(OFF1)
    disk.runs(lambda: disk.off(y, "CH2"))
    time.sleep(0.6)                                     # (the executor has gone on by then)
    disk.fails = OSError("disk full")
    disk.free.set()
    disk.join()
    assert "disk full" in stop[0].record_error and "disk full" in disk.engine.view().error
    assert isinstance(caught(lambda: disk.on(a, "CH1")), DsoError)
    disk.fails = None


def test_what_is_on_record_in_the_end_is_how_it_is(disk):
    """However many things happened while it hung: an older state never replaces a newer one."""
    a = _both_on(disk)
    x = disk.session("X")
    disk.hang()
    for ch in ("CH1", "CH2", "CH1"):
        disk.runs(lambda ch=ch: disk.off(x, ch))
        time.sleep(0.1)
    assert disk.goes_out(OFF2)
    disk.free.set()
    disk.join()
    assert disk.records[-1] == []
    disk.told(a, disk.on(a, renew=True))
    assert [(r["channel"], r["needs_off"]) for r in disk.records[-1]] == [("CH1", False)]


# ---- the thread that writes -----------------------------------------------------------------------------------------
def test_an_engine_has_not_stopped_before_its_last_write_has(disk):
    """Or an older record would land after the next engine's."""
    _both_on(disk)
    x, y = disk.session("X"), disk.session("Y")
    disk.hang()
    disk.runs(lambda: disk.off(x))
    assert disk.goes_out(OFF1)
    disk.runs(lambda: disk.off(y, "CH2"))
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
            got.append(caught(lambda: disk.engine.status(x)))
            got.append(caught(lambda: disk.engine.submit_status(x).result(5)))
            got.append(disk.engine.in_callback())
    disk.engine.add_listener(listener)
    disk.hang()
    disk.runs(lambda: disk.off(x))
    assert disk.goes_out(OFF1)
    disk.runs(lambda: disk.off(y, "CH2"))
    assert disk.goes_out(OFF2)
    disk.free.set()
    disk.join()
    assert [type(g) for g in got] == [WaitsForItself, WaitsForItself, bool] and got[2]


def test_two_kinds_of_instruments_keep_their_records_apart(tmp_path):
    supplies, boards = ObligationStore(tmp_path), ObligationStore(tmp_path, "io-boards.json")
    boards.save_state("k", model="m", endpoint="COM7", identity=None, records=[{"away": True}], latch=None)
    assert supplies.load("k") is None and boards.load("k")["records"] == [{"away": True}]
    assert not (tmp_path / OBLIGATIONS_FILE).exists()
