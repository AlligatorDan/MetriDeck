"""What the in-app help and the README promise about logging, and what they say can be clicked.

Prose, but prose a person acts on: a final review found sentences describing a different program from the
one on screen - a button said to appear when it is only ever greyed out, a meter recording whose times are
the PC's when its clock is synced said to be the meter's own, a log folder said to be fixed when `logs_dir`
moves it, and a waveform whose supplying instrument nobody named. Each claim is checked here, in the
sentence that has to carry it, so it cannot drift back out.
"""
from __future__ import annotations

import importlib
import re
from html import escape, unescape
from pathlib import Path

import pytest
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QCheckBox, QPushButton, QWidget

from metrideck.auxio.files import LeftOut
from metrideck.desk.busy_popup import BusyPopup, Holder, WaitingNote
from metrideck.desk.config import DeskConfig
from metrideck.desk.io_check import CheckDialog
from metrideck.desk.io_page import IoPage
from metrideck.desk.io_panel import ErrorsWindow
from metrideck.desk.io_port import OpenPortDialog, PortTerminal, PortWorker
from metrideck.desk.supplies_page import SuppliesPage
from metrideck.desk.window import help_html
from metrideck.instruments.registry import InstrumentConfig
from metrideck.service.bare_port import PortSettings

from .output_rig import LOAD, SUPPLY
from .test_io_page import Says
from .test_supplies_page import bench  # noqa: F401  (fixture)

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


# ---- the tabs for what can be switched ---------------------------------------------------------------------------
def _section(title: str) -> str:
    """From its heading to the next one."""
    found = re.findall(rf"<h2>\d+\. {re.escape(escape(title))}</h2>(.*?)(?=<h2>|</body>)", help_html(), flags=re.S)
    assert len(found) == 1, f"the help has {len(found)} sections called {title}"
    return found[0]


def _named(section: str) -> set[str]:
    """What it calls by its name, in bold."""
    return {unescape(_plain(bold)).rstrip(":,.") for bold in re.findall(r"<strong>(.*?)</strong>", section, flags=re.S)}


def _to_click(*widgets: QWidget) -> set[str]:
    """What can be clicked in them, also what is hidden just now."""
    return {text.replace("&", "") for widget in widgets for kind in (QPushButton, QCheckBox, QAction)
            for one in widget.findChildren(kind) if (text := one.text())}


def test_the_help_names_every_button_of_the_io_tab(qtbot, tmp_path, board_files):
    class NeverStarted(PortWorker):
        def start(self) -> None: pass

    page = IoPage(DeskConfig(path=tmp_path / "cfg.json"), make_worker=Says)
    qtbot.addWidget(page)
    page.set_instruments([InstrumentConfig("fixture", "bench-fixture", "COM7"), InstrumentConfig("relays", "relay-module", "COM8")])
    page.set_left_out([LeftOut("oven", "oven", "COM9", board_files / "oven.yaml", "its description file is gone")])
    board = page.panels["fixture"]
    windows = (CheckDialog(board.profile, board.config, page), ErrorsWindow("fixture", page),
               OpenPortDialog(page._config, page._new_terminal, parent=page),
               PortTerminal(PortSettings("text", "COM12"), NeverStarted, parent=page))
    assert len(windows) == 4
    board.connection_button.setText("Connect")                              # (it says one or the other)
    chips = {page.strip.chip(ident).text() for ident in page.panels}
    of_the_boards = {b.text() for panel in page.panels.values() for row in panel.outputs.values() for b in row.findChildren(QPushButton)}
    wanted = _to_click(page) - chips - of_the_boards - set(board.outputs) - _to_click(WaitingNote()) | {"Set", "Disconnect"}
    section = _section("I/O")
    assert len(wanted) > 25 and wanted - _named(section) == set()
    assert {"Outputs", "Inputs", "Commands", "Terminal"} <= _named(section)


def test_the_help_names_every_button_of_the_supplies_tab(qtbot, tmp_path, bench):  # noqa: F811
    page = SuppliesPage(DeskConfig(path=tmp_path / "cfg.json"))
    qtbot.addWidget(page, before_close_func=lambda w: qtbot.waitUntil(w.shutdown, timeout=5000))
    page.set_instruments([InstrumentConfig(SUPPLY, SUPPLY, address="tcp://192.168.1.50:5025"),
                          InstrumentConfig(LOAD, LOAD, address="tcp://192.168.1.51:5025")])
    chips = {page.strip.chip(ident).text() for ident in page.panels}
    of_the_note = _to_click(WaitingNote())
    wanted = _to_click(page) - chips - of_the_note
    section = _section("Supplies & Loads")
    assert len(wanted) >= 9 and wanted - _named(section) == set()


def test_the_help_names_every_button_that_has_to_do_with_scripts_and_safe_state(qtbot):
    popup = BusyPopup(Holder("fixture", "Bench fixture (Mega)", "s1", "soak_test.py", 4120), [], "fan")
    qtbot.addWidget(popup)
    note = WaitingNote()
    qtbot.addWidget(note)
    named = _named(_section("Safe State, and scripts in control"))
    assert {b.text() for b in popup.buttons()} | _to_click(note) | {"Allow again", "Enable again", "Safe State"} <= named


def test_only_scopes_and_meters_are_taken_over():
    """A supply, a load or a board is waited for, or its script is stopped."""
    for title in ("Supplies & Loads", "I/O", "Safe State, and scripts in control"):
        assert not {"Override", "Ask to release"} & _named(_section(title)), title
    assert re.search(r"scopes and meters", _plain(_section("Sharing instruments with the CLI, scripts and pytest")))


def test_what_the_help_says_about_a_board_that_somebody_connects():
    """Three things that surprise: an Arduino starts anew, uploading firmware needs the port, and nothing a person types is held
    back by the limits of the file."""
    about = _plain(_section("I/O"))
    assert re.search(r"Arduino[^.]*starts anew", about) and re.search(r"Disconnect[^.]*firmware", about)
    assert "limits of the file do not hold" in about
