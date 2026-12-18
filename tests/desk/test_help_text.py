"""What the in-app help and the README promise about logging.

Prose, but prose a person acts on: a final review found sentences describing a different program from the
one on screen - a button said to appear when it is only ever greyed out, a meter recording whose times are
the PC's when its clock is synced said to be the meter's own, a log folder said to be fixed when `logs_dir`
moves it, and a waveform whose supplying instrument nobody named. Each claim is checked here, in the
sentence that has to carry it, so it cannot drift back out.
"""
from __future__ import annotations

import importlib
import re
from pathlib import Path

import pytest

from metrideck.desk.window import help_html

README = Path(__file__).resolve().parents[2] / "README.md"
LOGGING_GUIDE = Path(__file__).resolve().parents[2] / "docs" / "guides" / "logging-storage-and-importers.md"
FLUKE_GUIDE = Path(__file__).resolve().parents[2] / "docs" / "guides" / "fluke-and-openlcr.md"


@pytest.fixture(autouse=True)
def no_instruments(monkeypatch):
    """Nothing here opens anything: these tests read two files, and a test that started reaching for a COM
    port or a VISA resource would be a test that stopped reading them."""

    def refuse(what: str):
        def blocked(*args, **kwargs):
            raise AssertionError(f"test tried to use {what}: {args} {kwargs}")
        return blocked

    for module_name, attribute, what in (
            ("pyvisa", "ResourceManager", "pyvisa: a USB/VISA scan or open"),
            ("serial", "Serial", "pyserial: a COM port")):
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        monkeypatch.setattr(module, attribute, refuse(what))


def _plain(html: str) -> str:
    """Help markup as plain text: tags and runs of whitespace gone, so a claim can be looked for whatever
    it is wrapped in."""
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


def _bullet(*words: str) -> str:
    """The help's entry about something - the whole list item, since that is the unit this help is written
    in - as plain text. Every `words` must appear in it, so the entry being read is the one being asked
    about: the meter's `Download recording` and the Log tab's are not the same claim."""
    entries = [_plain(li) for li in re.findall(r"<li>(.*?)</li>", help_html(), flags=re.S)]
    found = [li for li in entries if all(w in li for w in words)]
    assert found, f"the help has no entry about {' + '.join(words)}"
    return " ".join(found)


def test_the_download_button_is_greyed_out_rather_than_gone():
    """`Download recording` is always on the meter panel and disabled with the reason in its tooltip until
    the meter says a recording is running. Saying it appears only then sends people looking for a button
    that is sitting there greyed out at them."""
    about = _bullet("Download recording", "TrendPlot")
    assert re.search(r"greyed out|disabled", about), about
    assert "appears when" not in about, about


def test_a_downloaded_recording_says_whose_clock_its_times_are():
    """A meter whose clock has been synced is one the desk knows the time of, and its recording is written
    with times lined up with this PC; only an unsynced meter's recording keeps the meter's own face, and the
    panel warns when that is the case. The help named one clock and no warning."""
    about = _bullet("Download recording", "TrendPlot")
    lowered = about.lower()
    assert "sync" in lowered, about
    assert "pc" in lowered, about
    assert re.search(r"meter's own", about), about
    assert re.search(r"warn|says", about), about


def test_the_log_folder_the_help_names_is_a_default():
    """`logs_dir` in the desk settings moves the log folder. The help tells people where their log is and
    names the default as if it were the only place one can go."""
    about = _bullet("three files")
    assert "logs_dir" in about, about


def test_the_readme_says_which_instrument_a_logged_waveform_comes_from():
    """A log of a scope and a meter captures one instrument per waveform: the first one its readings name.
    The option's own line has to say that, and what happens when that instrument cannot be had, or nobody
    can tell afterwards which file is whose."""
    rows = [line for line in LOGGING_GUIDE.read_text(encoding="utf-8").splitlines()
            if line.startswith("| `--waveform-every")]
    assert rows, "the logging guide's option table has no --waveform-every row"
    lowered = rows[0].lower()
    assert re.search(r"first instrument", lowered), rows[0]
    assert "reading" in lowered, rows[0]
    assert "skip" in lowered or "note" in lowered, rows[0]


def test_the_help_says_the_same_about_its_waveforms_field():
    """The Log tab's `Waveforms` field is the same rule as the CLI's option, and says the same thing."""
    about = _bullet("Waveforms")
    assert re.search(r"first instrument", about.lower()), about
    assert "reading" in about.lower(), about


def test_help_describes_fluke_settings_form():
    """The Fluke panel's settings form: what it changes from the panel, that only values checked on the
    real meter are offered, and that every change saves the meter's present setup to a backup first."""
    about = _bullet("Fluke 123", "backup")
    lowered = about.lower()
    assert re.search(r"settings form", lowered), about
    assert re.search(r"only values checked on the real meter", lowered), about
    assert re.search(r"backup", lowered), about


def test_help_describes_both_fluke_settings_forms():
    """Final review 8: the help's Fluke entry describes the settings form on both bench-verified meters -
    the 123 and the 199C - and each one's own gate on writes: the 199C refuses every write while AUTO is
    on, and the 123's trigger level needs MANUAL on the meter."""
    about = _bullet("Fluke 123", "backup")
    assert "Fluke 123 and the Fluke 199C" in about, about
    assert "AUTO" in about and "MANUAL" in about, about
    assert "today, the Fluke 199C" not in about, "the help still says the 199C is the only meter"


def test_readme_describes_both_fluke_settings_forms():
    """Final review 8: the Fluke guide's changing-settings paragraph describes the settings form on both
    bench-verified meters - the 123 and the 199C - and their gates: the 199C refuses every write while
    AUTO is on, and the 123's trigger level needs MANUAL on the meter."""
    text = FLUKE_GUIDE.read_text(encoding="utf-8")
    para = next((line for line in text.splitlines() if line.startswith("**Changing settings:**")), None)
    assert para is not None, "the Fluke guide has no changing-settings paragraph"
    assert "Fluke 123 and the Fluke 199C" in para, para
    assert "AUTO" in para and "MANUAL" in para, para
    assert "123's writable table is still empty" not in para, para


def test_help_describes_math_channels():
    """Math channels replaced the old A - B toggle: the help's waveform entry names the `+ Math` button and
    the M1 channel it makes, and no longer describes the Flip control that went with the toggle."""
    about = _bullet("Waveform viewer")
    assert "+ Math" in about, about
    assert "M1" in about, about
    assert "Flip" not in help_html(), "the help still describes the removed Flip control"


def test_help_names_the_math_methods():
    """The help says how each math method computes, so a person can read a result: integration is a trapezoidal
    running sum from the first sample, the derivative is a finite-difference slope, and a filter is a zero-phase
    FFT filter with reflected padding whose cutoff must lie between 0 and half the sample rate."""
    about = _bullet("Waveform viewer")
    lowered = about.lower()
    assert "trapezoidal" in lowered and "first sample" in lowered, about
    assert "finite-difference" in lowered, about
    assert "zero-phase" in lowered and "fft" in lowered and "reflected" in lowered, about
    assert re.search(r"above 0 and below half the sample rate", about), about


def test_help_describes_fluke_depth_and_replay():
    """The 199C and 190-202 panels' Depth box and Replay row: what glitch detect off buys on a 199C (up to
    3,000 16-bit samples per input instead of 300 min/max pairs), that slow timebases give a labelled
    partial sweep, and that Back to live empties the meter's replay buffer."""
    about = _bullet("Depth", "Replay")
    assert "Fluke 199C" in about and "190-202" in about, about
    assert "3,000" in about and "300 min/max pairs" in about, about
    assert "partial sweep" in about.lower(), about
    assert "Capture frame" in about and "Back to live" in about, about
    assert "empties" in about, about
