"""`preserved()` in the engine: a snapshot it holds, restored in three phases, never by a stale snapshot."""
from __future__ import annotations

import threading
import time

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import ControlDenied, DsoError, SafeStateLatched

from .test_control_and_ends import _catch
from .test_engine import Bench


@pytest.fixture
def bench():
    b = Bench()
    yield b
    b.engine.close()


@pytest.fixture
def load():
    b = Bench("siglent-sdl1020x")
    yield b
    b.engine.close()


def _setup(bench, s, ch="CH1", volts=3.0, amps=0.5, on=True):
    bench.engine.apply(s, bench.auth(s), ch, volts=volts, amps=amps, on=on)


def test_settings_and_outputs_come_back_after_a_normal_end(bench):
    s = bench.session()
    _setup(bench, s)
    handle = bench.engine.begin_preserve(s, bench.auth(s))
    bench.engine.apply(s, bench.auth(s), "CH1", volts=9.0, amps=1.5)
    bench.engine.apply(s, bench.auth(s), "CH2", volts=1.0, on=True)
    report = bench.engine.finish_preserve(s, handle, normal=True)
    assert report.errors == ()
    assert bench.sim.setting("CH1") == (3.0, 0.5) and bench.sim.is_on("CH1")
    assert bench.sim.setting("CH2") == (5.0, 1.0) and not bench.sim.is_on("CH2")


def test_nothing_is_switched_on_before_every_setting_is_back(bench):
    s = bench.session()
    _setup(bench, s, "CH1")
    _setup(bench, s, "CH2")
    handle = bench.engine.begin_preserve(s, bench.auth(s))
    bench.engine.apply(s, bench.auth(s), "CH1", volts=9.0)
    bench.engine.apply(s, bench.auth(s), "CH2", volts=9.0)
    bench.sim.reply("CH2:VOLTage?", "7.0000", count=6)     # CH2 setting will not come back
    report = bench.engine.finish_preserve(s, handle, normal=True)
    assert report.errors and not bench.sim.is_on("CH1") and not bench.sim.is_on("CH2")
    assert bench.writes("OUTPut CH1,ON") == 1          # only the one before the block


def test_every_output_goes_off_before_any_setting_changes(bench):
    s = bench.session()
    _setup(bench, s, "CH1")
    handle = bench.engine.begin_preserve(s, bench.auth(s))
    bench.engine.apply(s, bench.auth(s), "CH2", volts=9.0, on=True)
    mark = len(bench.sim.trace)
    bench.engine.finish_preserve(s, handle, normal=True)
    sent = [e.detail for e in bench.sim.trace[mark:] if e.kind == "recv" and "?" not in e.detail]
    first_setting = next(i for i, d in enumerate(sent) if "VOLTage" in d or "CURRent" in d)
    assert {"OUTPut CH1,OFF", "OUTPut CH2,OFF"} <= set(sent[:first_setting])


def test_after_an_exception_the_settings_come_back_and_the_outputs_stay_off(bench):
    s = bench.session()
    _setup(bench, s)
    handle = bench.engine.begin_preserve(s, bench.auth(s))
    bench.engine.apply(s, bench.auth(s), "CH1", volts=9.0)
    bench.engine.finish_preserve(s, handle, normal=False)
    assert bench.sim.setting("CH1") == (3.0, 0.5) and not bench.sim.is_on("CH1")


def test_an_explicit_off_in_the_block_stays_off(bench):
    """The user's decision: even the same program's own OFF means it is not switched back on."""
    s = bench.session()
    _setup(bench, s, "CH1")
    _setup(bench, s, "CH2")
    handle = bench.engine.begin_preserve(s, bench.auth(s))
    result = bench.engine.apply(s, bench.auth(s), "CH1", on=False)
    bench.engine.apply(s, result.auth, "CH2", volts=4.0)
    report = bench.engine.finish_preserve(s, handle, normal=True)
    assert not bench.sim.is_on("CH1") and bench.sim.is_on("CH2")
    assert "CH1" in " ".join(report.notes)


def test_a_loads_own_off_during_a_mode_change_does_not_count_as_one(load):
    s = load.session()
    load.engine.apply_load(s, load.auth(s), level=1.0, on=True)
    handle = load.engine.begin_preserve(s, load.auth(s))
    load.engine.apply_load(s, load.auth(s), mode="CV", level=5.0)
    load.engine.finish_preserve(s, handle, normal=True)
    assert load.sim.is_on("input") and load.sim.load_mode == "CC" and load.sim.level("CC") == 1.0


def test_a_snapshot_made_stale_by_a_safe_state_writes_nothing(bench):
    s, desk = bench.session("A"), bench.session("desk")
    _setup(bench, s)
    handle = bench.engine.begin_preserve(s, bench.auth(s))
    bench.engine.apply(s, bench.auth(s), "CH1", volts=9.0)
    bench.engine.safe_state(desk)
    mark = len(bench.sim.trace)
    report = bench.engine.finish_preserve(s, handle, normal=True)
    assert report.errors and "Safe State" in report.errors[0]
    assert not [e for e in bench.sim.trace[mark:] if e.kind == "recv" and "?" not in e.detail]
    assert bench.sim.setting("CH1")[0] == 9.0


def test_a_snapshot_made_stale_by_another_programs_off_writes_nothing(bench):
    s, other = bench.session("A"), bench.session("B")
    _setup(bench, s, "CH1")
    _setup(bench, s, "CH2")
    handle = bench.engine.begin_preserve(s, bench.auth(s))
    bench.engine.apply(other, bench.auth(other), "CH2", on=False)
    mark = len(bench.sim.trace)
    report = bench.engine.finish_preserve(s, handle, normal=True)
    assert report.errors and "B switched CH2 off" in report.errors[0]
    assert not [e for e in bench.sim.trace[mark:] if e.kind == "recv" and "?" not in e.detail]
    assert bench.sim.is_on("CH1")


def test_an_unreportable_output_is_switched_off_but_never_back_on(bench):
    s = bench.session()
    bench.engine.apply(s, bench.auth(s), "CH3", on=True)
    handle = bench.engine.begin_preserve(s, bench.auth(s))
    report = bench.engine.finish_preserve(s, handle, normal=True)
    assert not bench.sim.is_on("CH3")
    assert any("CH3" in n for n in report.notes)
    assert bench.writes("OUTPut CH3,ON") == 1


def test_an_untouched_unreportable_output_is_left_alone(bench):
    s = bench.session()
    handle = bench.engine.begin_preserve(s, bench.auth(s))
    bench.engine.finish_preserve(s, handle, normal=True)
    assert bench.writes("OUTPut CH3,OFF") == 0


def test_blocks_do_not_nest(bench):
    s = bench.session()
    bench.engine.begin_preserve(s, bench.auth(s))
    with pytest.raises(DsoError, match="already"):
        bench.engine.begin_preserve(s, bench.auth(s))


def test_a_snapshot_needs_control(bench):
    a, b = bench.session("A"), bench.session("B")
    _setup(bench, a)
    with pytest.raises(ControlDenied):
        bench.engine.begin_preserve(b, bench.auth(b))


def test_a_safe_state_during_restoration_cuts_it_short(bench):
    s, desk = bench.session("A"), bench.session("desk")
    _setup(bench, s)
    handle = bench.engine.begin_preserve(s, bench.auth(s))
    bench.engine.apply(s, bench.auth(s), "CH1", volts=9.0)
    bench.at("CH1:VOLTage 3.0000", lambda: bench.engine.request_safe_state(desk))
    report = bench.engine.finish_preserve(s, handle, normal=True)
    assert report.errors and not bench.sim.is_on("CH1")
    with pytest.raises(SafeStateLatched):
        bench.on(s)


def test_an_on_that_fails_during_restoration_switches_off_what_it_had_switched_on(bench):
    s = bench.session()
    _setup(bench, s, "CH1")
    _setup(bench, s, "CH2")
    handle = bench.engine.begin_preserve(s, bench.auth(s))
    bench.engine.apply(s, bench.auth(s), "CH1", volts=9.0)
    bench.sim.ignore("OUTPut CH2,ON")
    report = bench.engine.finish_preserve(s, handle, normal=True)
    assert report.errors and not bench.sim.is_on("CH1") and not bench.sim.is_on("CH2")


def test_the_end_of_the_session_discards_its_snapshot(bench):
    s = bench.session()
    handle = bench.engine.begin_preserve(s, bench.auth(s))
    bench.engine.end_session(s, clean=True)
    s2 = bench.session()
    with pytest.raises(DsoError):
        bench.engine.finish_preserve(s2, handle, normal=True)
    bench.engine.begin_preserve(s2, bench.auth(s2))     # and the instrument is free for a new one


def test_a_block_that_changed_nothing_writes_nothing(bench):
    s = bench.session()
    _setup(bench, s)
    handle = bench.engine.begin_preserve(s, bench.auth(s))
    mark = len(bench.sim.trace)
    report = bench.engine.finish_preserve(s, handle, normal=True)
    assert report.errors == () and bench.sim.is_on("CH1")
    assert not [e for e in bench.sim.trace[mark:] if e.kind == "recv" and "?" not in e.detail]


def test_a_snapshot_over_the_profile_limit_is_refused(bench):
    s = bench.session()
    _setup(bench, s)
    bench.sim.reply("CH1:VOLTage?", "98.0000", 2)   # it says 98 V: a 32 V supply that cannot be restored to that
    with pytest.raises(DsoError, match="could not be restored safely"):
        bench.engine.begin_preserve(s, bench.auth(s))
    bench.engine.apply(s, bench.auth(s), "CH1", volts=3.0)
    assert bench.writes("CH1:VOLTage 98.0000") == 0


def test_an_explicit_off_in_the_block_stays_off_even_if_it_was_switched_on_again(bench):
    s = bench.session()
    _setup(bench, s)
    handle = bench.engine.begin_preserve(s, bench.auth(s))
    bench.engine.apply(s, bench.auth(s), "CH1", on=False)
    bench.engine.apply(s, bench.auth(s), "CH1", on=True)         # settings as before, and ON again
    report = bench.engine.finish_preserve(s, handle, normal=True)
    assert not bench.sim.is_on("CH1") and any("stays off" in n for n in report.notes)


def test_an_output_whose_settings_cannot_be_read_back_is_not_switched_back_on():
    import yaml

    from metrideck.drivers import loader
    from metrideck.drivers.scpi_profile import parse_profile_dict
    from metrideck.outputs.engine import OutputEngine
    from metrideck.outputs.profile import compiled
    from metrideck.outputs.sim import SimInstrument

    from .test_engine import Clock

    data = yaml.safe_load((loader._BUNDLED_PROFILES_DIR / "siglent_spd3303x.yaml").read_text(encoding="utf-8"))
    del data["commands"]["set_current"]["query"]
    data["commands"]["set_current"]["readback_verify"] = False
    profile = parse_profile_dict(data, source="test")
    sim, clock = SimInstrument(profile), Clock()
    engine = OutputEngine(compiled(profile), sim.connect, instrument_id="bench", clock=clock, sleep=clock.sleep)
    try:
        s = engine.open_session("script", pid=1)
        engine.apply(s, engine.auth(s), "CH1", volts=1.0, on=True)
        handle = engine.begin_preserve(s, engine.auth(s))
        engine.apply(s, engine.auth(s), "CH1", volts=15.0)
        engine.apply(s, engine.auth(s), "CH2", on=True)
        report = engine.finish_preserve(s, handle, normal=True)
        assert not sim.is_on("CH1") and any("cannot be read back" in e for e in report.errors)
    finally:
        engine.close()


def test_a_load_over_the_profile_limit_is_refused_too(load):
    s = load.session()
    mode = load.engine.status(s).output(LOAD_INPUT).mode
    load.sim.levels[mode] = 1e6
    with pytest.raises(DsoError, match="could not be restored safely"):
        load.engine.begin_preserve(s, load.auth(s))


def test_two_blocks_asked_for_at_once_do_not_nest(bench):
    """The second is admitted before the first has its snapshot."""
    s = bench.session()
    auth, real, out = bench.auth(s), bench.engine._run_begin_preserve, []
    second = threading.Thread(target=lambda: out.append(_catch(lambda: bench.engine.begin_preserve(s, auth))))

    def first(job):
        bench.engine._run_begin_preserve = real
        second.start()
        end = time.perf_counter() + 5
        while bench.engine._queue.empty() and time.perf_counter() < end:
            time.sleep(0.001)
        return real(job)
    bench.engine._run_begin_preserve = first
    handle = bench.engine.begin_preserve(s, auth)
    second.join(5)
    assert isinstance(out[0], DsoError) and "already open" in str(out[0])
    assert bench.engine.finish_preserve(s, handle, normal=True).errors == ()


def test_whoever_stops_waiting_for_a_block_that_was_just_opened_gets_it(bench):
    """Not: "no block was opened", with one that stays open."""
    s = bench.session()
    real, go = bench.engine._run_begin_preserve, threading.Event()
    bench.engine._run_begin_preserve = lambda job: (real(job), go.wait(5))[0]
    try:
        handle = bench.engine.begin_preserve(s, bench.auth(s), timeout=0.3)
    finally:
        go.set()
    assert bench.engine.finish_preserve(s, handle, normal=True).errors == ()
