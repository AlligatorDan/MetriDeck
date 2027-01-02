"""The pytest plugin: the `scope` and `instrument` fixtures."""
import contextlib
import re
import threading
import time

import pytest

from metrideck.instruments.fluke import Fluke123
from metrideck.service import app, launch
from metrideck.service.client import RemoteTransport


@pytest.fixture
def service_run(tmp_path, monkeypatch):
    """A real service process with a simulated scope and meter, started by whoever first needs it, with its
    folder and the instrument list under tmp_path. Whatever is running there is stopped at teardown."""
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path))
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    monkeypatch.setenv("METRIDECK_SERVICE_EXTRA_ARGS", "--fake --no-tray --idle-minutes 1")
    yield
    if launch.find_service() is not None:
        app.main(["--stop", "--force"])             # returns once the service's process has ended
    assert launch.find_service() is None, "the test's service is still running"


def _status() -> dict:
    return launch.fetch_status(launch.find_service(), protocol=2)


def _wait_for(condition, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, "condition not reached in time"
        time.sleep(0.02)


@contextlib.contextmanager
def _overriding_the_meter(flag, done):
    """While the block runs: once the file `flag` appears, MetriDeck takes the meter over, then creates `done`.
    It keeps the meter until the block ends. Yields what it found: `by_name`, whose hold it ended."""
    found, finished = {}, threading.Event()

    def overrider():
        deadline = time.monotonic() + 30
        while not flag.exists():
            if finished.is_set() or time.monotonic() > deadline:
                return
            time.sleep(0.01)
        gui = RemoteTransport.connect(launch.find_service(), name="MetriDeck", kind="gui", instrument="fluke123",
                                      protocol=2)
        try:
            found["by_name"] = gui.override()["name"]
            done.write_text("x")
            finished.wait(30)
        finally:
            gui.release()
            gui.close()

    thread = threading.Thread(target=overrider)
    thread.start()
    try:
        yield found
    finally:
        finished.set()
        thread.join(10)
        assert not thread.is_alive()


def test_fixture_fake_pass(pytester):
    pytester.makepyfile("""
        def test_board(scope):
            scope.ch1.set(scale=2)
            scope.timebase.scale = 500e-6
            assert scope.check(1, "freq", 990, 1010).passed
    """)
    r = pytester.runpytest("--metrideck-fake", "-p", "no:cacheprovider")
    r.assert_outcomes(passed=1)


def test_failure_writes_artifacts(pytester):
    pytester.makepyfile("""
        def test_board(scope):
            scope.timebase.scale = 500e-6
            scope.capture()
            scope.check(1, "freq", 2000, 3000)
    """)
    r = pytester.runpytest("--metrideck-fake", "-p", "no:cacheprovider")
    r.assert_outcomes(failed=1)
    art = pytester.path / "metrideck-artifacts"
    assert list(art.glob("*.npz")), list(art.iterdir()) if art.exists() else "no artifacts dir"
    r.stdout.fnmatch_lines(["*MetriDeck: saved capture*"])


def test_failure_without_capture_still_records_one(pytester):
    pytester.makepyfile("""
        def test_board(scope):
            scope.check(1, "freq", 2000, 3000)
    """)
    r = pytester.runpytest("--metrideck-fake", "--metrideck-artifacts", "evidence", "-p", "no:cacheprovider")
    r.assert_outcomes(failed=1)
    assert list((pytester.path / "evidence").glob("*.npz"))


def test_a_mask_that_fails_leaves_its_picture(pytester):
    pytester.makepyfile("""
        def test_board(scope):
            scope.ch1.scale = 2
            good = scope.capture()
            scope.check_mask(1, good, tol_v=0.5)             # passes: leaves nothing for the next test

        def test_another_reason():
            pass

        def test_without_a_mask(scope):
            scope.check(1, "freq", 2000, 3000)

        def test_bad_board(scope):
            scope.ch1.scale = 2
            good = scope.capture()
            good.ch1.volts[1000:1200] += 20
            scope.check_mask(1, good, tol_v=0.5)
    """)
    r = pytester.runpytest("--metrideck-fake", "-p", "no:cacheprovider")
    r.assert_outcomes(passed=2, failed=2)
    pictures = list((pytester.path / "metrideck-artifacts").glob("*_mask.svg"))
    assert len(pictures) == 1 and "test_bad_board" in pictures[0].name, pictures
    assert "<svg" in pictures[0].read_text(encoding="utf-8")


def test_passing_test_writes_no_artifacts(pytester):
    pytester.makepyfile("""
        def test_board(scope):
            scope.capture()
    """)
    r = pytester.runpytest("--metrideck-fake", "-p", "no:cacheprovider")
    r.assert_outcomes(passed=1)
    assert not (pytester.path / "metrideck-artifacts").exists()


def test_settings_restored_between_tests(pytester):
    pytester.makepyfile("""
        def test_one(scope):
            scope.ch1.scale = 2
            scope.gen.set("sine", 3e3, 2)
            scope.gen.enabled = True

        def test_two(scope):
            assert scope.ch1.scale == 10.0
            assert scope.gen.enabled is False
    """)
    r = pytester.runpytest("--metrideck-fake", "-p", "no:cacheprovider")
    r.assert_outcomes(passed=2)


def test_session_is_shared(pytester):
    pytester.makepyfile("""
        seen = []
        def test_one(metrideck_session):
            seen.append(id(metrideck_session))
        def test_two(metrideck_session):
            assert seen == [id(metrideck_session)]
    """)
    r = pytester.runpytest("--metrideck-fake", "-p", "no:cacheprovider")
    r.assert_outcomes(passed=2)


# ---- the instrument() fixture -------------------------------------------------------------------------

def test_instrument_fixture_through_service(pytester, service_run):
    pytester.makepyfile("""
        from metrideck.instruments.fluke import Fluke123
        from metrideck.service import launch

        seen = []

        def test_one(instrument):
            meter = instrument("fluke123")
            assert isinstance(meter, Fluke123)
            assert set(meter.readings()) == {"A.main", "A.sub", "B.main", "B.sub"}
            seen.append(meter)

        def test_two(instrument):                      # the run keeps one connection, and holds the meter
            assert instrument("fluke123") is seen[0]
            status = launch.fetch_status(launch.find_service(), protocol=2)
            assert status["instruments"]["fluke123"]["holder"]["name"] == "pytest"
    """)
    r = pytester.runpytest("-p", "no:cacheprovider")
    r.assert_outcomes(passed=2)
    _wait_for(lambda: _status()["instruments"]["fluke123"]["holder"] is None)      # closed at the run's end
    _wait_for(lambda: _status()["clients"] == [])


def test_fluke_only_run_leaves_hantek_free(pytester, service_run):
    pytester.makepyfile("""
        from metrideck.service import launch

        def test_meter(instrument):
            instrument("fluke123").readings()
            status = launch.fetch_status(launch.find_service(), protocol=2)
            assert status["instruments"]["hantek"]["holder"] is None
            assert [c["name"] for c in status["clients"]] == ["pytest"]     # no second client for the scope
            assert status["instruments"]["hantek"]["usb"] != "open"
    """)
    r = pytester.runpytest("-p", "no:cacheprovider")
    r.assert_outcomes(passed=1)


def test_override_ends_run(pytester, service_run, tmp_path):
    flag, done = tmp_path / "in-test-two", tmp_path / "overridden"
    pytester.makepyfile(test_three=f"""
        import time
        from pathlib import Path

        def test_one(instrument):
            instrument("fluke123").readings()

        def test_two(instrument):
            meter = instrument("fluke123")
            meter.readings()
            Path({str(flag)!r}).write_text("x")
            deadline = time.monotonic() + 20
            while not Path({str(done)!r}).exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            meter.readings()
            Path({str(tmp_path / "read-after")!r}).write_text("x")

        def test_three():
            Path({str(tmp_path / "three-ran")!r}).write_text("x")
    """)
    with _overriding_the_meter(flag, done) as found:
        r = pytester.runpytest("-p", "no:cacheprovider")
    out = r.stdout.str()
    assert r.ret == pytest.ExitCode.INTERRUPTED, out
    assert "pre-empted by MetriDeck" in out
    assert "remaining tests not run" in out
    assert "failed" not in r.parseoutcomes()
    assert not (tmp_path / "read-after").exists()
    assert not (tmp_path / "three-ran").exists()
    assert found["by_name"] == "pytest"


@pytest.mark.parametrize("tests_after", [0, 1])
def test_override_after_the_last_meter_call_still_ends_run(pytester, service_run, tmp_path, tests_after):
    """A meter has nothing to restore, so nothing else would notice: as with the scope's restore, the
    fixture's teardown finds the meter taken, and no further test starts."""
    flag, done = tmp_path / "in-test", tmp_path / "overridden"
    test_file = f"""
import time
from pathlib import Path

def test_only(instrument):
    instrument("fluke123").readings()
    Path({str(flag)!r}).write_text("x")
    deadline = time.monotonic() + 20
    while not Path({str(done)!r}).exists() and time.monotonic() < deadline:
        time.sleep(0.01)
"""
    if tests_after:
        test_file += f"""
def test_later():
    Path({str(tmp_path / "later-ran")!r}).write_text("x")
"""
    pytester.makepyfile(test_idle=test_file)
    with _overriding_the_meter(flag, done):
        r = pytester.runpytest("-p", "no:cacheprovider")
    out = r.stdout.str()
    assert r.ret == pytest.ExitCode.INTERRUPTED, out
    assert "pre-empted by MetriDeck" in out
    assert "remaining tests not run" in out
    assert "ERROR" not in out, out
    assert not (tmp_path / "later-ran").exists()


def test_instrument_wait_notice_names_the_meter(pytester, service_run):
    holder = Fluke123.connect("fluke123", name="holder-app")
    try:
        pytester.makepyfile("def test_x(instrument):\n    instrument('fluke123')\n")
        r = pytester.runpytest("--metrideck-wait-scope", "0.3", "-p", "no:cacheprovider")
    finally:
        holder.close()
    r.assert_outcomes(failed=1)
    out = r.stdout.str()
    assert re.search(r"waiting for holder-app \(PID \d+\) to finish with the meter \(fluke123\)", out), out
    assert "ScopeBusy" in out


def test_instrument_hantek_is_the_scope_fixture(pytester):
    pytester.makepyfile("""
        def test_one(instrument, request):
            s = instrument("hantek")
            assert s is request.getfixturevalue("scope")
            s.ch1.scale = 2

        def test_two(instrument):                      # restored, as with the `scope` fixture
            assert instrument("hantek").ch1.scale == 10.0
    """)
    r = pytester.runpytest("--metrideck-fake", "-p", "no:cacheprovider")
    r.assert_outcomes(passed=2)


def test_instrument_fake_uses_no_service(pytester, tmp_path, monkeypatch):
    def no_service(*args, **kwargs):
        raise AssertionError("--metrideck-fake must not use the service")

    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path))
    monkeypatch.setattr(launch, "ensure_service", no_service)
    pytester.makepyfile("""
        def test_meter(instrument):
            meter = instrument("fluke123")
            assert meter.readings()["A.main"] is not None
            assert instrument("fluke123") is meter
    """)
    r = pytester.runpytest("--metrideck-fake", "-p", "no:cacheprovider")
    r.assert_outcomes(passed=1)


@pytest.mark.parametrize("model", ["fluke199c", "siglent-spd3303x", "siglent-sds800x-hd"])
def test_no_simulated_meter_answers_for_another_instrument(pytester, tmp_path, monkeypatch, model):
    """The simulated Fluke 123 did, and a test of a supply passed on its readings."""
    from metrideck.instruments.registry import add_instrument

    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    add_instrument(model, "COM250" if model.startswith("fluke") else "192.0.2.1", id="dut")
    pytester.makepyfile(f"""
        import pytest

        @pytest.mark.parametrize("name", ["dut", {model!r}])
        def test_it(instrument, name):
            instrument(name)
    """)
    result = pytester.runpytest("--metrideck-fake", "-p", "no:cacheprovider")
    assert result.ret != 0 and result.parseoutcomes().get("passed", 0) == 0
    result.stdout.fnmatch_lines([f"*no simulated {model}*"])


def test_a_name_that_nobody_has_gets_no_simulated_meter(pytester, tmp_path, monkeypatch):
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    pytester.makepyfile("""
        def test_meter(instrument):
            instrument("fluke132")
    """)
    r = pytester.runpytest("--metrideck-fake", "-p", "no:cacheprovider")
    assert r.parseoutcomes().get("passed", 0) == 0
    r.stdout.fnmatch_lines(["*no instrument is called 'fluke132'*"])


def test_a_test_whose_settings_the_scope_does_not_take_back_fails(pytester):
    pytester.makepyfile("""
        def test_one(scope):
            scope.ch1.scale = 2
            send = scope.transport.write
            scope.transport.write = lambda cmd: None if ":SCALe " in cmd else send(cmd)

        def test_two(scope):
            pass
    """)
    r = pytester.runpytest("--metrideck-fake", "-p", "no:cacheprovider")
    r.assert_outcomes(passed=2, errors=1)
    r.stdout.fnmatch_lines(["*did not take back*CHANnel1:SCALe*"])


def test_evidence_of_two_parameters_does_not_share_a_file(pytester):
    pytester.makepyfile("""
        import pytest

        @pytest.mark.parametrize("volts", ["+5", "5", "-5", "A", "a", "1 2", "1_2"])
        def test_board(scope, volts):
            assert False
    """)
    r = pytester.runpytest("--metrideck-fake", "-p", "no:cacheprovider")
    r.assert_outcomes(failed=7)
    assert len(list((pytester.path / "metrideck-artifacts").glob("*.npz"))) == 7


# ---- I/O boards -------------------------------------------------------------------------------------------------
def test_a_board_is_back_at_safe_for_the_next_test(pytester, board_files):
    pytester.makepyfile("""
        def test_one(instrument):
            instrument("bench-fixture").set("dut_power", "on")

        def test_two(instrument):
            io = instrument("bench-fixture")
            assert io.read("dut_power").value == "off"
            assert io.sim.received.count("ID?") == 1            # the same connection
    """)
    pytester.runpytest("--metrideck-fake").assert_outcomes(passed=2)


@pytest.mark.parametrize("ends", ["pass", "assert False"])
def test_a_test_that_only_looks_at_a_board_switches_nothing(pytester, board_files, ends):
    """Somebody has left the relay on with `metrideck io set`."""
    pytester.makepyfile(f"""
        def test_one(instrument):
            io = instrument("bench-fixture")
            io.sim.change("dut_power", "on")
            assert io.read("lid").value == "closed"
            {ends}

        def test_two(instrument):
            io = instrument("bench-fixture")
            assert io.sim.outputs["dut_power"] == "on"
            io.set("fan", 40)

        def test_three(instrument):
            assert instrument("bench-fixture").sim.outputs == {{"dut_power": "off", "fan": 100}}
    """)
    failed = int(ends != "pass")
    pytester.runpytest("--metrideck-fake").assert_outcomes(passed=3 - failed, failed=failed)


def test_a_board_that_cannot_be_made_safe_fails_the_test_that_used_it(pytester, board_files):
    pytester.makepyfile("""
        def test_one(instrument):
            io = instrument("bench-fixture")
            io.set("dut_power", "on")
            io.sim.stuck["dut_power"] = "on"

        def test_two():
            pass
    """)
    result = pytester.runpytest("--metrideck-fake")
    result.assert_outcomes(passed=2, errors=1)
    result.stdout.fnmatch_lines(["*SafeStateError*dut_power*"])


def test_of_two_boards_that_are_not_safe_both_are_named(pytester, board_files):
    from metrideck.instruments.registry import add_instrument

    add_instrument("bench-fixture", "COM251", id="second")
    pytester.makepyfile("""
        def test_one(instrument):
            for name in ("bench-fixture", "second"):
                io = instrument(name)
                io.set("dut_power", "on")
                io.sim.stuck["dut_power"] = "on"
    """)
    result = pytester.runpytest("--metrideck-fake")
    result.assert_outcomes(passed=1, errors=1)
    assert result.stdout.str().count("dut_power") >= 2
    result.stdout.fnmatch_lines(["*SafeStateError*dut_power*;*dut_power*"])


def test_an_output_that_cannot_report_itself_is_a_warning(pytester, board_files):
    file = board_files / "bench-fixture.yaml"
    file.write_text(file.read_text("utf-8").replace("    safe: off\n", "    safe: off\n    readback: none\n")
                    .replace("K1={dut_power} ", ""), "utf-8")
    pytester.makepyfile("""
        def test_one(instrument):
            instrument("bench-fixture").set("dut_power", "on")

        def test_two(instrument):
            instrument("bench-fixture").read("lid")
    """)
    result = pytester.runpytest_subprocess("--metrideck-fake")          # (warnings of its own)
    result.assert_outcomes(passed=2, warnings=1)
    result.stdout.fnmatch_lines(["*bench-fixture: dut_power cannot report itself*"])


def test_a_board_that_was_taken_away_is_opened_again_for_the_next_test(pytester, board_files):
    pytester.makepyfile("""
        import pytest
        from metrideck import SafeStateLatched

        seen = []

        def test_one(instrument):
            io = instrument("bench-fixture")
            io.set("dut_power", "on")
            io._backend._io.safe_state("somebody else")
            with pytest.raises(SafeStateLatched):
                io.set("dut_power", "on")
            seen.append(io)

        def test_two(instrument):
            assert instrument("bench-fixture") is not seen[0]
    """)
    pytester.runpytest("--metrideck-fake").assert_outcomes(passed=2)


def test_a_test_fails_if_nobody_can_say_that_its_board_is_safe(pytester, board_files):
    """The service has died in the middle of the test, for example."""
    pytester.makepyfile("""
        from metrideck.errors import ServiceGone

        def gone(*args, **kwargs):
            raise ServiceGone("the MetriDeck service has gone")

        def test_one(instrument):
            io = instrument("bench-fixture")
            io.set("dut_power", "on")
            io._backend.view = gone

        def test_two(instrument):
            io = instrument("bench-fixture")
            assert io.read("lid").value == "closed"
            io._backend.view = gone                     # it has only looked: nothing to say
    """)
    result = pytester.runpytest("--metrideck-fake")
    result.assert_outcomes(passed=2, errors=1)
    result.stdout.fnmatch_lines(["*SafeStateError*bench-fixture*may not be*"])


def test_another_program_that_has_the_board_by_now_is_left_alone(pytester, board_files):
    pytester.makepyfile("""
        seen = []

        def test_one(instrument):
            io = instrument("bench-fixture")
            io.set("dut_power", "on")
            engine = io._backend._io
            stop = engine.safe_state("somebody else")
            other = engine.open_session("ripple_test.py", pid=4711)
            engine.rearm(other, stop.revision)
            engine.set(other, "dut_power", "on")
            seen.append(engine)

        def test_two():
            assert {o.channel: o.asked for o in seen[0].view().outputs}["dut_power"] == "on"
    """)
    pytester.runpytest("--metrideck-fake").assert_outcomes(passed=2)


def test_a_failed_setup_leaves_evidence_too(pytester):
    pytester.makepyfile("""
        import pytest

        @pytest.fixture
        def powered(scope):
            assert not "the board is up"

        def test_board(powered):
            pass
    """)
    pytester.runpytest("--metrideck-fake", "-p", "no:cacheprovider").assert_outcomes(errors=1)
    assert list((pytester.path / "metrideck-artifacts").glob("*test_board*.npz"))


def test_the_capture_of_one_test_is_no_evidence_for_the_next(pytester):
    pytester.makepyfile("""
        def test_one(scope):
            scope.capture()

        def test_two(scope):
            assert scope.last_capture is None
    """)
    pytester.runpytest("--metrideck-fake").assert_outcomes(passed=2)
