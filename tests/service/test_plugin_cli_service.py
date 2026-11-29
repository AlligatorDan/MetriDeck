"""The pytest plugin and the `freescope-cli` CLI share the scope through the scope service."""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from freescope.cli import main
from freescope.service.client import RemoteTransport

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "test_example_board.py"


def test_example_suite_passes_through_service(pytester, fake_service):
    _, _, ep = fake_service
    pytester.makepyfile(test_board=EXAMPLE.read_text(encoding="utf-8"))
    names: list[str] = []
    watcher = RemoteTransport.connect(ep, name="watcher", kind="gui")
    unsub = watcher.subscribe(lambda e: names.append(((e.get("status") or {}).get("holder") or {}).get("name")))
    try:
        r = pytester.runpytest_inprocess("-p", "no:cacheprovider")
        r.assert_outcomes(passed=7)
        deadline = time.monotonic() + 3
        while "pytest" not in names and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        unsub()
        watcher.close()
    assert "pytest" in names


def test_preempted_run_stops_as_interrupted(pytester, fake_service, tmp_path):
    _, _, ep = fake_service
    flag = tmp_path / "in-test-two"
    done = tmp_path / "overridden"
    pytester.makepyfile(test_three=f"""
        import time
        from pathlib import Path

        def test_one(scope):
            scope.measure(1, "freq")

        def test_two(scope):
            scope.measure(1, "freq")
            Path({str(flag)!r}).write_text("x")
            deadline = time.monotonic() + 10
            while not Path({str(done)!r}).exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            scope.measure(1, "freq")

        def test_three(scope):
            scope.measure(1, "freq")
            Path({str(tmp_path / "three-ran")!r}).write_text("x")
    """)
    result = {}

    def overrider():
        deadline = time.monotonic() + 10
        while not flag.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        gui = RemoteTransport.connect(ep, name="FreeScope", kind="gui")
        try:
            result["revoked"] = gui.override()
            done.write_text("x")
            time.sleep(0.5)           # keep the scope while the test notices
        finally:
            gui.release()
            gui.close()

    th = threading.Thread(target=overrider)
    th.start()
    r = pytester.runpytest_inprocess("-p", "no:cacheprovider")
    th.join(10)
    assert r.ret == pytest.ExitCode.INTERRUPTED
    out = r.stdout.str()
    assert "pre-empted by FreeScope" in out
    assert "remaining tests not run" in out
    assert not (tmp_path / "three-ran").exists()
    assert "failed" not in r.parseoutcomes()
    assert result["revoked"]["name"] == "pytest"


def test_plugin_wait_scope_busy(pytester, fake_service):
    _, _, ep = fake_service
    holder = RemoteTransport.connect(ep, name="holder-app", kind="client")
    try:
        pytester.makepyfile("def test_x(scope):\n    scope.measure(1, 'freq')\n")
        with holder.hold():
            r = pytester.runpytest_inprocess("--freescope-wait-scope", "0.3", "-p", "no:cacheprovider")
    finally:
        holder.close()
    r.assert_outcomes(errors=1)
    assert "ScopeBusy" in r.stdout.str()
    assert "holder-app" in r.stdout.str()


def test_cli_waits_with_notice(fake_service):
    _, _, ep = fake_service
    holder = RemoteTransport.connect(ep, name="holder-app", kind="client")
    cm = holder.hold()
    cm.__enter__()

    service, _, _ = fake_service

    def let_go():
        deadline = time.monotonic() + 10
        while not service.status()["waiting"] and time.monotonic() < deadline:
            time.sleep(0.01)
        cm.__exit__(None, None, None)
        holder.close()

    th = threading.Thread(target=let_go)
    th.start()
    r = CliRunner().invoke(main, ["info"])
    th.join(5)
    assert r.exit_code == 0, r.output
    assert r.stderr.count("waiting for") == 1, r.stderr


def test_cli_wait_scope_exit_2(fake_service):
    _, _, ep = fake_service
    holder = RemoteTransport.connect(ep, name="holder-app", kind="client")
    try:
        with holder.hold():
            r = CliRunner().invoke(main, ["--wait-scope", "0.2", "info"])
    finally:
        holder.close()
    assert r.exit_code == 2, r.output
    assert "scope busy" in r.stderr.lower()


def test_preemption_during_last_restore_still_interrupts(pytester, fake_service, tmp_path):
    _, _, ep = fake_service
    flag, done = tmp_path / "in-test", tmp_path / "overridden"
    pytester.makepyfile(test_last=f"""
        import time
        from pathlib import Path

        def test_only(scope):
            scope.ch1.scale = 2          # something for the teardown to restore
            Path({str(flag)!r}).write_text("x")
            deadline = time.monotonic() + 10
            while not Path({str(done)!r}).exists() and time.monotonic() < deadline:
                time.sleep(0.01)
    """)

    def overrider():
        deadline = time.monotonic() + 10
        while not flag.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        gui = RemoteTransport.connect(ep, name="FreeScope", kind="gui")
        try:
            gui.override()
            done.write_text("x")
            time.sleep(0.5)
        finally:
            gui.release()
            gui.close()

    th = threading.Thread(target=overrider)
    th.start()
    r = pytester.runpytest_inprocess("-p", "no:cacheprovider")
    th.join(10)
    assert r.ret == pytest.ExitCode.INTERRUPTED
    assert "pre-empted by FreeScope" in r.stdout.str()


def test_preemption_mid_run_stops_remaining_tests(pytester, fake_service, tmp_path):
    """Overridden while test_first is idle: its restore sees the pre-emption; the next setup must stop the run
    (not error with "did not yield a value")."""
    _, _, ep = fake_service
    flag, done = tmp_path / "in-test", tmp_path / "overridden"
    pytester.makepyfile(test_mid=f"""
        import time
        from pathlib import Path

        def test_first(scope):
            scope.ch1.scale = 2
            Path({str(flag)!r}).write_text("x")
            deadline = time.monotonic() + 10
            while not Path({str(done)!r}).exists() and time.monotonic() < deadline:
                time.sleep(0.01)

        def test_second(scope):
            scope.measure(1, "freq")

        def test_third(scope):
            scope.measure(1, "freq")
    """)

    def overrider():
        deadline = time.monotonic() + 10
        while not flag.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        gui = RemoteTransport.connect(ep, name="FreeScope", kind="gui")
        try:
            gui.override()
            done.write_text("x")
            time.sleep(0.5)
        finally:
            gui.release()
            gui.close()

    th = threading.Thread(target=overrider)
    th.start()
    r = pytester.runpytest_inprocess("-p", "no:cacheprovider", "-rA")
    th.join(10)
    out = r.stdout.str()
    assert r.ret == pytest.ExitCode.INTERRUPTED, out
    assert "pre-empted by FreeScope" in out
    assert "remaining tests not run" in out
    assert "did not yield a value" not in out
    assert "ERROR" not in out, out
    assert "test_second" not in out and "test_third" not in out, out
