import json

import pytest
from click.testing import CliRunner

from freescope import Scope
from freescope.cli import main
from freescope.fake import FakeTransport


def run(*args):
    return CliRunner().invoke(main, ["--fake", *args])


def test_info():
    r = run("info")
    assert r.exit_code == 0, r.output
    assert "DSO2D15" in r.output


def test_info_json():
    r = run("--json", "info")
    assert r.exit_code == 0, r.output
    data = json.loads(r.stdout)
    assert data["identity"]["model"] == "DSO2D15"
    assert data["ch1"]["scale"] == 10.0


def test_set_echoes_actuals():
    r = run("--json", "set", "ch1", "scale=2", "offset=0")
    assert r.exit_code == 0, r.output
    data = json.loads(r.stdout)
    assert data["scale"] == 2.0 and data["offset"] == 0.0


def test_get_ch1_defaults():
    r = run("--json", "get", "ch1")
    assert r.exit_code == 0, r.output
    data = json.loads(r.stdout)
    assert data["scale"] == 10.0 and data["enabled"] is True


def test_set_unknown_key_exit2():
    r = run("set", "ch1", "volume=11")
    assert r.exit_code == 2
    assert "error:" in r.output


def test_measure_json():
    r = run("--json", "measure", "ch1", "freq", "vpp")
    assert r.exit_code == 0, r.output
    data = json.loads(r.stdout)
    assert data["freq"] == pytest.approx(1000, rel=0.01)


def test_measure_human():
    r = run("measure", "1", "freq")
    assert r.exit_code == 0, r.output
    assert "CH1 freq" in r.output and "kHz" in r.output


def test_check_pass_exit0():
    r = run("check", "ch1", "freq", "990..1010")
    assert r.exit_code == 0, r.output
    assert "PASS" in r.output


def test_check_fail_exit1():
    r = run("check", "ch1", "freq", "2k..3k")
    assert r.exit_code == 1
    assert "FAIL" in r.output


def test_check_no_signal_exit1():
    # each CLI run gets a fresh fake (CH2 off), so --enable turns CH2 on for this command only
    r = run("check", "ch2", "freq", "990..1010", "--enable")
    assert r.exit_code == 1
    assert "no signal" in r.output


def test_check_disabled_channel_exit2():
    r = run("check", "ch2", "freq", "990..1010")
    assert r.exit_code == 2
    assert "CH2 is off" in r.output


def test_check_json():
    r = run("--json", "check", "ch1", "freq", "2k..3k")
    assert r.exit_code == 1
    data = json.loads(r.stdout)
    assert data["passed"] is False and data["value"] == pytest.approx(1000, rel=0.01)


def test_bad_range_exit2():
    r = run("check", "ch1", "freq", "10..1")
    assert r.exit_code == 2
    assert "error:" in r.output


def test_bad_channel_exit2():
    r = run("measure", "ch3", "freq")
    assert r.exit_code == 2


def test_timeout_exit2_no_traceback(monkeypatch):
    monkeypatch.setattr(Scope, "open", classmethod(lambda cls, *a, **k: Scope(FakeTransport(hang=True))))
    r = CliRunner().invoke(main, ["info"])
    assert r.exit_code == 2
    assert "error:" in r.output
    assert "Traceback" not in r.output


def test_scope_not_found_exit2(monkeypatch):
    from freescope.errors import ScopeNotFound

    def nothing(cls, *a, **k):
        raise ScopeNotFound("no Hantek DSO2000 scope found on USB")
    monkeypatch.setattr(Scope, "open", classmethod(nothing))
    r = CliRunner().invoke(main, ["info"])
    assert r.exit_code == 2
    assert "no Hantek" in r.output


def test_capture_files(tmp_path):
    csv_p, npz_p = tmp_path / "out.csv", tmp_path / "out.npz"
    r = run("capture", "--csv", str(csv_p), "--npz", str(npz_p))
    assert r.exit_code == 0, r.output
    assert csv_p.exists() and npz_p.exists()


def test_capture_reports_frozen_frame(monkeypatch):
    transport = FakeTransport()
    scope = Scope(transport)
    scope.capture()
    scope.running = False
    monkeypatch.setattr(Scope, "open", classmethod(lambda cls, *args, **kwargs: cls(transport)))

    human = run("capture")
    assert human.exit_code == 0, human.output
    assert "Frozen frame" in human.stdout
    structured = run("--json", "capture")
    assert structured.exit_code == 0, structured.output
    assert json.loads(structured.stdout)["fresh"] is False


def test_watch_count():
    r = run("watch", "ch1", "freq", "--every", "0", "--count", "3")
    assert r.exit_code == 0, r.output
    assert len([ln for ln in r.stdout.splitlines() if "freq" in ln]) == 3


def test_eng_suffix():
    r = run("--json", "set", "timebase", "scale=500u")
    assert r.exit_code == 0, r.output
    assert json.loads(r.stdout)["scale"] == pytest.approx(0.0005)


def test_gen_on_and_off():
    r = run("--json", "gen", "sine", "1k", "2")
    assert r.exit_code == 0, r.output
    data = json.loads(r.stdout)
    assert data["shape"] == "sine" and data["enabled"] is True
    r = run("--json", "gen", "off")
    assert r.exit_code == 0, r.output
    assert json.loads(r.stdout)["enabled"] is False


def test_raw():
    r = run("raw", ":TIMebase:SCALe?")
    assert r.exit_code == 0, r.output
    assert "5.000000e-03" in r.output


def test_info_timebase_units():
    r = run("info")
    assert "scale=5ms/div" in r.output
    assert "scale=10V/div" in r.output


def test_help_summaries_not_truncated():
    r = CliRunner().invoke(main, ["--help"])
    assert "e.g.\n" not in r.output


ROOT_HELP = """Usage: main [OPTIONS] COMMAND [ARGS]...

  Control a Hantek DSO2000-series oscilloscope (DSO2D15) over USB.

Options:
  -i, --instrument NAME  The instrument to use: hantek (the default) or a
                         configured one (freescope-cli instruments list). On a
                         Fluke 123: capture, measure, watch and fluke.
  --fake                 Use the built-in simulated instrument (no hardware).
  --resource TEXT        VISA resource string (default: first DSO2000 found).
  --timeout FLOAT        I/O timeout in seconds.  [default: 3.0]
  --strict               Error if the scope keeps a different value than
                         requested.
  --json                 Print JSON instead of text.
  --direct               Open the instrument directly (USB or serial port), not
                         through the scope service. Refused for log, which
                         always uses the service.
  --wait-scope S         Seconds to wait for another program to finish with the
                         instrument (default: wait indefinitely).
  --help                 Show this message and exit.

Commands:
  acquire      Acquisition: freescope-cli acquire type=average count=16...
  arb          Upload one period from FILE (.csv/.txt/.npy, values -1..1)...
  burst        Generator burst: freescope-cli burst 3 (cycles) |...
  capture      Capture all enabled channels, or read the frozen frame if...
  check        Pass/fail: freescope-cli check ch1 freq 990..1010.
  find         Find events: freescope-cli find ch1 pulses width_lt=400u...
  fluke        Control a Fluke 123 ScopeMeter over its serial cable:...
  gen          Built-in generator: freescope-cli gen sine 1k 2 |...
  get          Show settings of ch1, ch2, timebase, trigger or gen.
  info         Identity and a summary of the current settings.
  instruments  The instruments FreeScope knows: the Hantek, and the meters...
  log          Log readings from one or more instruments until --duration...
  measure      Measure items on a channel (freescope-cli measure ch1 freq...
  mod          Generator modulation: freescope-cli mod am freq=200...
  raw          Send any SCPI command (freescope-cli raw ":TIMebase:SCALe?").
  set          Change settings: freescope-cli set ch1 scale=2 offset=0 |...
  spectrum     Amplitude spectrum: strongest peaks and THD.
  stats        Cycle statistics (period jitter, widths, duty) or a...
  status       Who is using each instrument, as the running FreeScope...
  trigger      Trigger mode and its settings: freescope-cli trigger pulse...
  watch        Live readout for troubleshooting (Ctrl-C to stop).
"""


def test_root_help_is_the_help_it_always_was(monkeypatch):
    """Review C1: `freescope-cli --help` is byte-identical to main (68450d7). The root `-i` option's help
    says what it said there - a simulator a service happens to report is documented in the README, not
    woven into the 123's help - and this is the whole help, wrapped as it was at 80 columns."""
    monkeypatch.setenv("COLUMNS", "80")                   # the width main's help was captured wrapped at
    r = CliRunner().invoke(main, ["--help"])
    assert r.exit_code == 0
    assert r.output == ROOT_HELP


def test_ctrl_c_during_check_is_not_a_pass(monkeypatch):
    """Review I6."""
    def interrupted(self, *a, **k):
        raise KeyboardInterrupt
    monkeypatch.setattr(Scope, "check", interrupted)
    r = run("check", "ch1", "freq", "990..1010")
    assert r.exit_code == 130


def test_unexpected_exception_exit2(monkeypatch):
    """Review I7: anything unexpected is an error (2), never a check failure (1)."""
    def boom(self, *a, **k):
        raise TypeError("something odd")
    monkeypatch.setattr(Scope, "capture", boom)
    r = run("capture")
    assert r.exit_code == 2
    assert "error:" in r.output and "Traceback" not in r.output
