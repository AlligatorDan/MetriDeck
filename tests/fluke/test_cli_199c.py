"""`metrideck fluke trend ...` and the logs for the Fluke 199C (Task 5): its TrendPlot channels are R1 and R2,
`--stop-recording` is the only way a recording is downloaded, the download summary's first step is the stamp
the 199C puts there, and a log that reads a recording 199C keeps recording.

Nothing here touches a serial port, a real meter, the user's instrument registry or a real MetriDeck service:
the meters are `sim199c.fake_link`, the registry is the empty one `tests/fluke/conftest.py` points every test at,
and the one service a test needs is a `ScopeService` of its own, in this process, on a simulated 199C, stopped
again at teardown."""
from __future__ import annotations

import csv
import json
import os
from datetime import timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner

from metrideck.cli import main as cli_main
from metrideck.datalog.trend import split_channel_names
from metrideck.instruments.fluke import Fluke123, sim123
from metrideck.instruments.fluke import link as link_module
from metrideck.instruments.fluke import sim199c
from metrideck.instruments.fluke.codec import parse_setup
from metrideck.instruments.fluke.profiles import PROFILE_199C
from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter
from metrideck.instruments.fluke.sim199c import FakeFluke199CPort

_FAKE190_ENV = "METRIDECK_FAKE_FLUKE190"
_RECORD_ROWS = 1825                 # the recorded TrendPlot of readings 1 and 2: 1825 steps (fixtures/199c/README.md)


@pytest.fixture(autouse=True)
def no_meter_pauses(monkeypatch):
    """The pauses a real meter needs, switched off: the simulated one answers as soon as it is asked."""
    for name in ("_PAUSE_S", "_CHAR_GAP_S", "_SETTLE_S", "_STATUS_PAUSE_S"):
        monkeypatch.setattr(link_module, name, 0.0)
    monkeypatch.setattr(link_module, "_RETRY_PAUSES_S", (0.0, 0.0, 0.0))


def _serve_fakes(monkeypatch, shape: str):
    """A MetriDeck service of this test's own, with the instrument arguments `metrideck service --fake` gives it
    and `METRIDECK_FAKE_FLUKE190` set to `shape` (`1` a Series II, `199c` the Fluke 199C). The desk config and
    the documents folder are redirected, and a test that looks for a service of its own is refused. Returns
    (`started`, `make`): `make(mode)` starts the service, with `sim199c` links in `mode`, and the list every link
    the service opens is put in; `started` is stopped at teardown by the fixture that calls this."""
    from metrideck.desk import config as desk_config
    from metrideck.fake import FakeTransport
    from metrideck.service import app as service_app
    from metrideck.service import launch
    from metrideck.service.endpoint import service_dir
    from metrideck.service.server import ScopeService

    def refuse_start(*args, **kwargs):
        raise AssertionError("a test tried to start a MetriDeck service of its own")

    monkeypatch.setattr(launch, "start_service", refuse_start)
    monkeypatch.setenv(_FAKE190_ENV, shape)
    home = Path(os.environ["METRIDECK_INSTRUMENTS"]).parent
    monkeypatch.setenv("METRIDECK_DESK_CONFIG", str(home / "metrideck.json"))
    monkeypatch.setattr(desk_config, "documents_dir", lambda: home / "Documents")
    started: list = []

    def make(mode: str = "scope") -> list:
        links: list = []
        real = sim199c.fake_link

        def served(**kwargs):
            link = real(mode=mode)
            links.append(link)
            return link

        monkeypatch.setattr(sim199c, "fake_link", served)
        arguments = service_app._instruments(fake=True)
        service = ScopeService(lambda resource, ms: FakeTransport(), idle_s=None, endpoint_dir=service_dir(),
                               **arguments)
        service.start()
        started.append(service)
        return links

    return started, make


@pytest.fixture
def fake_199c(monkeypatch):
    """A MetriDeck service of this test's own, serving a simulated 199C in `mode` (`sim199c.fake_link`'s mode:
    "trend" is recording, "trend_stopped" is not, "scope" has no record). It is the slot
    `METRIDECK_FAKE_FLUKE190=199c` gives `metrideck service --fake`, so `-i fluke199c` reaches it the way a
    configured meter is reached. `make(mode)` returns the list every simulated link the service opens is put in,
    so a test can read `link._port.stopped_by` after the command has run."""
    started, make = _serve_fakes(monkeypatch, "199c")
    try:
        yield make
    finally:
        for service in started:
            service.stop()


@pytest.fixture
def fake_190(monkeypatch):
    """A MetriDeck service of this test's own, serving a simulated Fluke 190 Series II (`METRIDECK_FAKE_FLUKE190=1`):
    a service-reported meter, which no instrument registry can hold."""
    started, make = _serve_fakes(monkeypatch, "1")
    try:
        yield make
    finally:
        for service in started:
            service.stop()


def run_cli(*args):
    """`metrideck`, in this process, against the service the test started."""
    return CliRunner().invoke(cli_main, list(args))


def port_of(link):
    return link._port


# ---- split_channel_names -------------------------------------------------------------------------------

@pytest.mark.parametrize("text, names, expected", [
    ("AB", ("A", "B"), ("A", "B")),
    ("ab", ("A", "B"), ("A", "B")),
    ("A", ("A", "B"), ("A",)),
    ("B", ("A", "B"), ("B",)),
    ("R1R2", ("R1", "R2"), ("R1", "R2")),
    ("r1,r2", ("R1", "R2"), ("R1", "R2")),
    ("R2", ("R1", "R2"), ("R2",)),
    ("R1", ("R1", "R2"), ("R1",)),
    ("ABCD", ("A", "B", "C", "D"), ("A", "B", "C", "D")),
    ("bc", ("A", "B", "C", "D"), ("B", "C")),
])
def test_split_channel_names_reads_names_in_the_meters_order(text, names, expected):
    assert split_channel_names(text, names) == expected


@pytest.mark.parametrize("text, names", [
    ("BA", ("A", "B")),              # out of the meter's order
    ("AA", ("A", "B")),              # a repeat
    ("R1R1", ("R1", "R2")),
    ("R2R1", ("R1", "R2")),
    ("R3", ("R1", "R2")),            # not a channel of this meter
    ("A", ("R1", "R2")),
    ("", ("A", "B")),
    (",", ("A", "B")),
])
def test_split_channel_names_refuses_what_is_not_a_channel_list(text, names):
    with pytest.raises(ValueError, match="channels must be"):
        split_channel_names(text, names)


def test_split_channel_names_says_the_names_it_has():
    with pytest.raises(ValueError) as refused:
        split_channel_names("R3", ("R1", "R2"))
    assert str(refused.value) == """channels must be "R1", "R2" or "R1R2", not 'R3'"""


# ---- the 199C through `-i` ------------------------------------------------------------------------------

def test_dash_i_reaches_the_199c_the_service_serves(fake_199c):
    """`-i fluke199c fluke trend download R1` is a command to the simulated 199C, not to a 123 nor to nothing:
    the link the service opened is the 199C's own port, and its profile names R1 and R2."""
    links = fake_199c("scope")
    result = run_cli("-i", "fluke199c", "fluke", "trend", "download", "R1")
    assert result.exit_code == 2, result.output                    # no TrendPlot is on in scope mode
    assert "Fluke QW 11 rejected" in result.stderr, result.stderr  # the 199C itself refused reading 1's record
    assert "names no channel" not in result.stderr, result.stderr
    assert links and isinstance(port_of(links[0]), FakeFluke199CPort)


# ---- trend download R1 / R2 ----------------------------------------------------------------------------

def test_stop_recording_downloads_the_recording_of_reading_one(fake_199c, tmp_path):
    """`trend download R1 --stop-recording --csv x.csv` on a recording 199C writes the whole record: the
    header and 1825 steps, and the recording is ended by the download, as asked."""
    links = fake_199c("trend")
    out = tmp_path / "x.csv"
    result = run_cli("-i", "fluke199c", "fluke", "trend", "download", "R1", "--stop-recording", "--csv", str(out))
    assert result.exit_code == 0, result.output
    with open(out, newline="", encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    assert len(rows) - 1 == _RECORD_ROWS, len(rows)
    assert rows[0][0] == "time_s"
    assert port_of(links[0]).stopped_by is not None               # the download is what ended it


def test_without_stop_recording_a_recording_199c_is_refused_and_not_stopped(fake_199c, tmp_path):
    """Without `--stop-recording` the refusal says why, and what to add, and the meter's recording goes on."""
    links = fake_199c("trend")
    out = tmp_path / "x.csv"
    result = run_cli("-i", "fluke199c", "fluke", "trend", "download", "R1", "--csv", str(out))
    assert result.exit_code == 2, result.output
    assert "--stop-recording" in result.stderr, result.stderr
    assert "is recording a TrendPlot" in result.stderr, result.stderr
    assert "(add --stop-recording to download it anyway; the recording ends)" in result.stderr, result.stderr
    assert port_of(links[0]).stopped_by is None
    assert port_of(links[0]).recording is True
    assert not out.exists()


def test_a_stopped_199c_downloads_without_stop_recording(fake_199c, tmp_path):
    """A recording that has ended needs no word from the user: nothing is ended, so nothing is refused."""
    links = fake_199c("trend_stopped")
    out = tmp_path / "x.csv"
    result = run_cli("-i", "fluke199c", "fluke", "trend", "download", "R2", "--csv", str(out))
    assert result.exit_code == 0, result.output
    assert port_of(links[0]).stopped_by is None


def test_trend_download_a_on_a_199c_names_its_channels(fake_199c):
    fake_199c("trend")
    result = run_cli("-i", "fluke199c", "fluke", "trend", "download", "A")
    assert result.exit_code == 2, result.output
    assert "R1" in result.stderr and "R2" in result.stderr, result.stderr
    assert "'A'" in result.stderr, result.stderr


def test_trend_download_help_names_the_199c_channels(fake_199c):
    fake_199c("trend")
    result = run_cli("-i", "fluke199c", "fluke", "trend", "download", "--help")
    assert result.exit_code == 0, result.output
    assert "[R1|R2]" in result.stdout, result.stdout
    assert "R1|R2|R1R2" in result.stdout, result.stdout
    assert "--stop-recording" in result.stdout, result.stdout
    assert "reading R1 or R2" in result.stdout, result.stdout      # the prose names the readings
    assert "--log R1R2" in result.stdout, result.stdout
    # the 123's wording is gone for a 199C: no input A or B, no `--log AB`, no `A|B|AB` or `[A|B]` anywhere
    for words in ("input A", "A or B", "--log AB", "A|B|AB", "[A|B]", "both inputs"):
        assert words not in result.stdout, (words, result.stdout)


def test_the_199c_summary_gives_the_newest_pair_from_the_first_step(fake_199c):
    """The 199C's stamp marks the first step, so the newest pair is the first plus pairs-1 steps; the summary
    says both, as the meter's own times."""
    fake_199c("trend")
    record = FlukeScopeMeter(sim199c.fake_link(mode="trend")).trend("R1", stop_recording=True)
    pairs = len(record.minimum)
    newest = record.meter_start + timedelta(seconds=(pairs - 1) * record.step_s)
    result = run_cli("-i", "fluke199c", "fluke", "trend", "download", "R1", "--stop-recording")
    assert result.exit_code == 0, result.output
    assert (f"  meter clock: first pair {record.meter_start.isoformat()}, newest pair {newest.isoformat()}"
            in result.stdout), result.stdout


# ---- --log ---------------------------------------------------------------------------------------------

def test_log_of_both_readings_with_stop_recording_writes_both_channels(fake_199c, tmp_path):
    links = fake_199c("trend")
    out = tmp_path / "logs"
    result = run_cli("-i", "fluke199c", "fluke", "trend", "download", "--log", "R1R2", "--stop-recording",
                     "--out", str(out))
    assert result.exit_code == 0, result.output
    csvs = list(out.glob("*.csv"))
    assert len(csvs) == 1, list(out.iterdir())
    header = csvs[0].read_text(encoding="utf-8").splitlines()[0].split(",")
    assert any(".R1." in column for column in header), header
    assert any(".R2." in column for column in header), header
    assert port_of(links[0]).stopped_by is not None
    sidecar = json.loads(csvs[0].with_suffix(".json").read_text(encoding="utf-8"))
    assert set(sidecar["channels"]) == {"R1", "R2"}
    assert sidecar["channels"]["R1"]["unit"] and sidecar["channels"]["R1"]["step_s"] == 0.2
    # the 199C's stamp is its first step, so its grid is dated like a 123's: no relative-time fallback, no
    # "does not say how" notice, and every row carries its time
    assert sidecar["time_source"] in ("pc", "meter"), sidecar["time_source"]
    assert "time_note" not in sidecar
    assert all("times" not in channel for channel in sidecar["channels"].values())   # none is relative
    assert all(channel["meter_start"] for channel in sidecar["channels"].values())
    rows = csvs[0].read_text(encoding="utf-8").splitlines()[1:]
    assert rows and all(row.split(",")[0] for row in rows), rows[:2]
    journal = next(out.glob("*.events.jsonl")).read_text(encoding="utf-8")
    assert "does not say how" not in journal and "does not say how" not in result.output


def test_log_without_stop_recording_is_refused_and_writes_nothing(fake_199c, tmp_path):
    links = fake_199c("trend")
    out = tmp_path / "logs"
    result = run_cli("-i", "fluke199c", "fluke", "trend", "download", "--log", "R1R2", "--out", str(out))
    assert result.exit_code == 2, result.output
    assert "--stop-recording" in result.stderr, result.stderr
    assert port_of(links[0]).stopped_by is None
    assert not out.exists() or not list(out.iterdir())


def test_the_log_channel_names_are_read_in_the_meters_order(fake_199c, tmp_path):
    fake_199c("trend")
    result = run_cli("-i", "fluke199c", "fluke", "trend", "download", "--log", "R2R1", "--stop-recording",
                     "--out", str(tmp_path))
    assert result.exit_code == 2, result.output
    assert "R1" in result.stderr and "R2" in result.stderr, result.stderr


# ---- logs reading a 199C ----------------------------------------------------------------------------------

def test_a_log_reading_a_recording_199c_keeps_it_recording_and_says_why(fake_199c, tmp_path):
    """`log --read fluke199c:R1` on a 199C that is recording: every `QM` the log sends is refused by the
    meter's guard, the row says why, and the recording is never stopped (`stopped_by` stays None)."""
    links = fake_199c("trend")
    out = tmp_path / "logs"
    result = run_cli("log", "--read", "fluke199c:R1", "--rows", "1", "--out", str(out))
    assert port_of(links[0]).stopped_by is None
    assert port_of(links[0]).recording is True
    assert result.exit_code == 0, result.output               # a refused sample is a blank row, not a failed log
    assert "warning row 0 fluke199c.R1: Fluke 199C is recording a TrendPlot" in result.output, result.output
    assert "RecordingWouldStop" not in result.output          # a message, not a traceback or a class name
    journal = next(out.glob("*.events.jsonl")).read_text(encoding="utf-8")
    assert '"kind": "error"' in journal and "is recording a TrendPlot" in journal, journal




# ---- the direct route to a registered 199C ---------------------------------------------------------------

def test_direct_dash_i_199c_opens_its_registered_port_with_its_own_profile(monkeypatch, tmp_path):
    """`-i fluke199c fluke --direct trend download R1`: the meter is opened on the port the registry gives the
    199C (COM9 - not a `--port`, and not a 123's), with the 199C's profile, and the download reads its record.
    The serial link is the real `SerialLink`; only the port under it is the simulated 199C's, so no real port is
    opened. `METRIDECK_INSTRUMENTS` is the empty registry of conftest, so the 199C is added to it here."""
    from metrideck import cli_fluke
    from metrideck.instruments import registry
    from metrideck.instruments.fluke.profiles import PROFILE_199C

    registry.add_instrument("fluke199c", "COM9", path=Path(os.environ["METRIDECK_INSTRUMENTS"]))
    real = link_module.SerialLink
    port = FakeFluke199CPort(mode="trend")
    opened: list[tuple[str, object]] = []

    def serial_link(name, **kwargs):
        opened.append((name, kwargs.get("profile")))
        return real(name, open_port=lambda *args, **kw: port, **kwargs)

    monkeypatch.setattr(cli_fluke, "SerialLink", serial_link)
    out = tmp_path / "x.csv"
    result = run_cli("-i", "fluke199c", "fluke", "--direct", "trend", "download", "R1", "--stop-recording",
                     "--csv", str(out))
    assert result.exit_code == 0, result.output
    assert opened == [("COM9", PROFILE_199C)], opened
    assert port.stopped_by is not None                              # the download read the recording and ended it
    assert out.exists()


# ---- the registered-port route is the registered meters' own; power on is the 123's alone ------------------

def test_a_series_ii_direct_without_a_port_is_still_the_missing_port_usage_error(fake_190, monkeypatch):
    """`-i fluke190 fluke --direct id` (no --port): a Series II is served, not registered, so `--direct` finds no
    port of its own - the usage error it gave before the registered-port route existed - and no port is opened."""
    from metrideck import cli_fluke

    fake_190("1")

    def no_port_opened(*args, **kwargs):
        pytest.fail("a serial port was opened for a Series II with no port given")

    monkeypatch.setattr(cli_fluke, "SerialLink", no_port_opened)
    result = run_cli("-i", "fluke190", "fluke", "--direct", "id")
    assert result.exit_code == 2, result.output
    assert "no meter port: give --port" in result.stderr, result.stderr


@pytest.mark.parametrize("args", [("power", "on"), ("--direct", "power", "on")])
def test_power_on_is_refused_for_a_named_199c_without_opening_a_port(monkeypatch, args):
    """`-i fluke199c fluke power on` (with or without --direct): the switch-on is the 123's alone. The 199C's
    registered port is not used, and nothing reaches `Fluke123.switch_on` or a serial port."""
    from metrideck import cli_fluke
    from metrideck.instruments import registry

    registry.add_instrument("fluke199c", "COM9", path=Path(os.environ["METRIDECK_INSTRUMENTS"]))

    def refuse(*args, **kwargs):
        pytest.fail("power on reached the meter for a named 199C")

    monkeypatch.setattr(Fluke123, "switch_on", refuse)
    monkeypatch.setattr(cli_fluke, "SerialLink", refuse)
    result = run_cli("-i", "fluke199c", "fluke", *args)
    assert result.exit_code == 2, result.output
    assert "power on is for the Fluke 123 only" in result.stderr, result.stderr


# ---- a 199C whose record stamp cannot be read -------------------------------------------------------------

def test_a_199c_record_without_a_readable_stamp_is_relative_with_no_unknown_placement_notice(
        fake_199c, monkeypatch, tmp_path):
    """A single-reading log of a 199C whose stamp the meter could not read: its times are relative (the
    channel says so, its column is blank), the overall `time_source` is "relative" too - it claims no clock -
    and the unknown-placement notice is not given, because that sentence is for a Series II, whose stamp
    placement is unknown, and not for a 199C that simply had no stamp."""
    import dataclasses

    from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter as Meter

    fake_199c("trend")
    real = Meter.trend

    def unstamped(self, channel, **kwargs):
        return dataclasses.replace(real(self, channel, **kwargs), meter_start=None, meter_stamp=None)

    monkeypatch.setattr(Meter, "trend", unstamped)
    out = tmp_path / "logs"
    result = run_cli("-i", "fluke199c", "fluke", "trend", "download", "--log", "R1", "--stop-recording",
                     "--out", str(out))
    assert result.exit_code == 0, result.output
    csv_path = next(out.glob("*.csv"))
    sidecar = json.loads(csv_path.with_suffix(".json").read_text(encoding="utf-8"))
    assert sidecar["time_source"] == "relative", sidecar["time_source"]
    assert sidecar["channels"]["R1"]["times"] == "relative"
    assert "time_note" not in sidecar
    assert "does not say how" not in result.output
    rows = csv_path.read_text(encoding="utf-8").splitlines()[1:]
    assert rows and all(row.split(",")[0] == "" for row in rows), rows[:2]


def test_a_service_only_199c_gives_the_missing_port_error_under_direct_and_opens_nothing(fake_199c, monkeypatch):
    """The simulated service reports a 199C on the port FAKE199C, and the registry file does not list it: that
    meter is served, not registered. `--direct` without `--port` must not take the service's port (the shared
    direct opener would open it): it gives the missing-port usage error it gave before the registered route, and
    no serial link is made."""
    from metrideck import cli_fluke

    fake_199c("trend")

    def no_port_opened(*args, **kwargs):
        pytest.fail("a serial port was opened for a service-only 199C")

    monkeypatch.setattr(cli_fluke, "SerialLink", no_port_opened)
    monkeypatch.setattr(link_module, "SerialLink", no_port_opened)
    result = run_cli("-i", "fluke199c", "fluke", "--direct", "trend", "download", "R1")
    assert result.exit_code == 2, result.output
    assert "no meter port: give --port" in result.stderr, result.stderr


def test_a_123_without_a_readable_stamp_keeps_its_time_source_pc(tmp_path):
    """A Fluke 123 whose record stamp cannot be read: its channel is relative, but its log's `time_source` stays
    what it was at e29e202 - "pc" when this computer's clock and the meter's agree (here they are read at the
    same instant, so they do) - and it carries no `time_note`, because a 123's stamp placement is known."""
    import dataclasses

    from metrideck.datalog.trend import save_trend_log
    from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter as Meter

    meter = Meter(sim123.fake_link(mode="trend"))
    now = meter.clock()
    real = Meter.trend

    def unstamped(self, channel, **kwargs):
        return dataclasses.replace(real(self, channel, **kwargs), meter_start=None, meter_stamp=None)

    Meter.trend = unstamped
    try:
        csv_path = save_trend_log(meter, "A", tmp_path, instrument="fluke123", pc_now=lambda: now)
    finally:
        Meter.trend = real
    sidecar = json.loads(csv_path.with_suffix(".json").read_text(encoding="utf-8"))
    assert sidecar["time_source"] == "pc", sidecar["time_source"]
    assert sidecar["channels"]["A"]["times"] == "relative"
    assert "time_note" not in sidecar


def test_direct_takes_the_registry_entrys_port_not_the_service_reported_one(fake_199c, monkeypatch, tmp_path):
    """`-i` resolved the service's 199C on FAKE199C, and a registry entry for the same meter on COM9 appears before
    `--direct` looks for its port (a concurrent `instruments add`). The port opened is the registry entry's, COM9,
    with the 199C's profile - never the FAKE199C `-i` was resolved to. The serial link is the real `SerialLink`
    over a simulated 199C, so no real port is opened."""
    from metrideck import cli_fluke
    from metrideck.instruments.registry import InstrumentConfig

    fake_199c("trend")
    entry = InstrumentConfig("fluke199c", "fluke199c", "COM9")
    real_load = cli_fluke.load_instruments
    monkeypatch.setattr(cli_fluke, "load_instruments", lambda *a, **k: [*real_load(*a, **k), entry])
    port = FakeFluke199CPort(mode="trend")
    real = link_module.SerialLink
    opened: list[tuple[str, object]] = []

    def serial_link(name, **kwargs):
        opened.append((name, kwargs.get("profile")))
        return real(name, open_port=lambda *args, **kw: port, **kwargs)

    monkeypatch.setattr(cli_fluke, "SerialLink", serial_link)
    out = tmp_path / "x.csv"
    result = run_cli("-i", "fluke199c", "fluke", "--direct", "trend", "download", "R1", "--stop-recording",
                     "--csv", str(out))
    assert result.exit_code == 0, result.output
    assert opened == [("COM9", PROFILE_199C)], opened
    assert "FAKE199C" not in [name for name, _ in opened]


# ---- trend stats: a 199C is told it has no statistics before anything is asked (final review C1) -------------

def test_trend_stats_on_a_stopped_199c_says_it_has_no_statistics_and_asks_it_nothing(fake_199c):
    """A 199C's readings are R1 and R2, with no TrendPlot statistics to read, and asking whether its TrendPlot is on
    is a question it hears: `stats` says so first, and sends the meter no IS, QW or QM after its identity."""
    links = fake_199c("trend_stopped")
    result = run_cli("-i", "fluke199c", "fluke", "trend", "stats")
    assert result.exit_code != 0
    assert "has no TrendPlot statistics to read" in result.output
    assert "TrendPlot is not on" not in result.output
    asked = [line for link in links for line in port_of(link).log if line.startswith(("IS", "QW", "QM", "QS"))]
    assert asked == []


def test_top_level_direct_dash_i_199c_opens_its_registered_port_with_its_own_profile(monkeypatch, tmp_path):
    """`metrideck -i fluke199c --direct capture ...` (final review I3): the top-level `--direct` opens the 199C on
    the port the registry gives it, with the 199C's profile, as `fluke --direct` does - not with the 123's connect,
    which refuses a real 199C's identity. The serial link is the real `SerialLink` over a simulated 199C's port."""
    from metrideck import cli_fluke
    from metrideck.instruments import registry

    registry.add_instrument("fluke199c", "COM9", path=Path(os.environ["METRIDECK_INSTRUMENTS"]))
    real = link_module.SerialLink
    port = FakeFluke199CPort(mode="scope")
    opened: list[tuple[str, object]] = []

    def serial_link(name, **kwargs):
        opened.append((name, kwargs.get("profile")))
        return real(name, open_port=lambda *args, **kw: port, **kwargs)

    def no_real_port(name, *args, **kwargs):
        raise AssertionError(f"a real serial port was opened: {name}")

    monkeypatch.setattr(cli_fluke, "SerialLink", serial_link)
    # any other route (the 123's own connect included) fails here, before the operating system is asked for COM9
    monkeypatch.setattr(link_module, "_open_serial", no_real_port)
    csv_path = tmp_path / "scope.csv"
    result = run_cli("-i", "fluke199c", "--direct", "capture", "--csv", str(csv_path))
    assert result.exit_code == 0, result.output
    assert opened == [("COM9", PROFILE_199C)], opened
    assert csv_path.exists()



def _r2_has_no_record(monkeypatch):
    """The simulated 199C refuses R2's record as a meter with none does: acknowledge 2, error word 0."""
    original = FakeFluke199CPort._waveform

    def refuse_r2(self, argument):
        if argument.partition(",")[0] == "21":
            raise sim123._Rejected(2, 0)
        return original(self, argument)

    monkeypatch.setattr(FakeFluke199CPort, "_waveform", refuse_r2)


def test_a_log_with_a_missing_slot_reports_only_the_channel_it_saved_in_json(fake_199c, monkeypatch, tmp_path):
    """Final review I4: R2 has no record, so the log keeps R1 alone. The JSON `channels` names what was saved, and
    `left_out` says why R2 is not there - not the two channels asked for."""
    _r2_has_no_record(monkeypatch)
    fake_199c("trend_stopped")
    out = tmp_path / "logs"
    result = run_cli("--json", "-i", "fluke199c", "fluke", "trend", "download", "--log", "R1R2", "--stop-recording",
                     "--out", str(out))
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["channels"] == "R1"
    assert list(data["left_out"]) == ["R2"]
    sidecar = json.loads(next(out.glob("*.json")).read_text(encoding="utf-8"))
    assert list(sidecar["channels"]) == ["R1"]


def test_a_log_with_a_missing_slot_headlines_only_the_saved_channel(fake_199c, monkeypatch, tmp_path):
    _r2_has_no_record(monkeypatch)
    fake_199c("trend_stopped")
    result = run_cli("-i", "fluke199c", "fluke", "trend", "download", "--log", "R1R2", "--stop-recording",
                     "--out", str(tmp_path / "logs"))
    assert result.exit_code == 0, result.output
    assert "TrendPlot R1: logged" in result.output
    assert "TrendPlot R1 and R2" not in result.output
    assert "R2 left out of this log" in result.output


# ---- fluke set and fluke settings --choices (Task 6) ------------------------------------------------------

_MANUAL_199C_RAW = bytes.fromhex(
    json.loads((Path(__file__).parent / "fixtures" / "199c" / "01_Aprobe00_backup.fluke-setup.json")
               .read_text(encoding="utf-8"))["raw_hex"])


def _serve_manual_199c(monkeypatch, captures_dir: Path):
    """A service of this test's own serving a simulated 199C whose present setup is a recorded manual one
    (`fixtures/199c`, AUTO off), so a `set` is allowed. The documents folder is redirected as `_serve_fakes`
    does, and a test that looks for a service of its own is refused. The desk config is a real file written
    here, with `captures_dir` set explicitly to `captures_dir` (review I6: the config is never the defaults
    a missing file would give). Returns (`service`, `port`); the fixture that calls this stops the service."""
    from metrideck.desk import config as desk_config
    from metrideck.desk.config import DeskConfig
    from metrideck.fake import FakeTransport
    from metrideck.service import app as service_app
    from metrideck.service import launch
    from metrideck.service.endpoint import service_dir
    from metrideck.service.server import ScopeService

    def refuse_start(*args, **kwargs):
        raise AssertionError("a test tried to start a MetriDeck service of its own")

    monkeypatch.setattr(launch, "start_service", refuse_start)
    monkeypatch.setenv(_FAKE190_ENV, "199c")
    home = Path(os.environ["METRIDECK_INSTRUMENTS"]).parent
    monkeypatch.setenv("METRIDECK_DESK_CONFIG", str(home / "metrideck.json"))
    monkeypatch.setattr(desk_config, "documents_dir", lambda: home / "Documents")
    DeskConfig(captures_dir=captures_dir, path=home / "metrideck.json").save()
    port = FakeFluke199CPort(mode="scope")
    port.setup = _MANUAL_199C_RAW

    def served():
        link = link_module.SerialLink(port.port, profile=PROFILE_199C,
                                      open_port=lambda *args, **kwargs: port)
        link.open()
        return link

    monkeypatch.setattr(sim199c, "fake_link", served)
    arguments = service_app._instruments(fake=True)
    service = ScopeService(lambda resource, ms: FakeTransport(), idle_s=None, endpoint_dir=service_dir(),
                           **arguments)
    service.start()
    return service, port


@pytest.fixture
def manual_199c(monkeypatch, tmp_path):
    """The service of this test's own on a simulated 199C with a manual (AUTO off) setup, stopped at
    teardown, with a real desk config whose captures folder is `tmp_path/captures` (review I6). Yields the
    simulated port, for its log and its faults."""
    service, port = _serve_manual_199c(monkeypatch, tmp_path / "captures")
    try:
        yield port
    finally:
        service.stop()


def _captures_root(tmp_path) -> Path:
    """Where this test's desk config puts captures: the explicit folder written into its config file."""
    return tmp_path / "captures"


def test_set_one_value_prints_readback_and_backup(manual_199c, tmp_path):
    result = run_cli("-i", "fluke199c", "fluke", "set", "Timebase", "200us")
    assert result.exit_code == 0, result.output + str(result.exception)
    assert "Timebase = 200 µs/div" in result.output
    backup_line = next(line for line in result.output.splitlines() if line.startswith("backup: "))
    backup = Path(backup_line.removeprefix("backup: "))
    assert backup.exists()
    assert backup.parent == _captures_root(tmp_path) / "setup-backups" / "fluke199c"
    assert backup.name.endswith(".fluke-setup.json")


def test_set_one_write_takes_every_pair(manual_199c):
    """One set for all pairs: the probe is applied first, so the range is offered at the new factor."""
    result = run_cli("-i", "fluke199c", "fluke", "set", "A range", "5 V/div", "A probe", "10")
    assert result.exit_code == 0, result.output + str(result.exception)
    assert "A probe = 10:1" in result.output
    assert "A range = 5 V/div" in result.output
    assert "backup: " in result.output


def test_set_odd_pairs_refused_before_opening(fake_199c):
    links = fake_199c()
    result = run_cli("-i", "fluke199c", "fluke", "set", "Timebase")
    assert result.exit_code == 2, result.output
    assert "NAME VALUE pairs" in result.stderr
    assert links == []                        # refused before the meter was opened: no link was made


def test_set_unknown_name_refused_before_opening(fake_199c):
    links = fake_199c()
    result = run_cli("-i", "fluke199c", "fluke", "set", "Brightness", "5")
    assert result.exit_code == 2, result.output
    assert "unknown or read-only setting(s): Brightness" in result.stderr
    assert links == []


def test_set_unverified_value_lists_choices(manual_199c, tmp_path):
    port = manual_199c
    port.log.clear()
    result = run_cli("-i", "fluke199c", "fluke", "set", "Timebase", "2 ns/div")
    assert result.exit_code == 2, result.output
    assert "5 ns/div" in result.stderr        # parse_value's words, listing the verified choices
    assert "PS" not in port.log               # nothing was sent (the driver's IS/QS reads before parsing are allowed)
    backups = _captures_root(tmp_path) / "setup-backups" / "fluke199c"
    assert not backups.exists() or not list(backups.glob("*.fluke-setup.json"))   # and no backup was written


def test_set_json_output(manual_199c, tmp_path):
    result = run_cli("--json", "-i", "fluke199c", "fluke", "set", "Timebase", "200us")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["command"] == "set"
    assert data["settings"]["Timebase"] == "200 µs/div"
    backup = Path(data["backup"])
    assert backup.exists()
    assert backup.parent == _captures_root(tmp_path) / "setup-backups" / "fluke199c"


def test_settings_choices_lists_writable(fake_199c):
    fake_199c()
    result = run_cli("-i", "fluke199c", "fluke", "settings", "--choices")
    assert result.exit_code == 0, result.output
    assert "Trigger slope: rising, falling" in result.output
    assert "Trigger source: A, B, Ext" in result.output
    assert "Timebase:" in result.output
    assert "A probe:" in result.output


# ---- fix round 1: I1, I3, I5, I7 -------------------------------------------------------------------------

def test_set_zero_arguments_refused_before_opening(fake_199c):
    """I1: a bare `set` with no arguments refuses with exit 2 before the meter is opened - it must not
    reach `set_settings` with an empty dict and write the setup back unchanged."""
    links = fake_199c()
    result = run_cli("-i", "fluke199c", "fluke", "set")
    assert result.exit_code == 2, result.output
    assert "NAME VALUE pairs" in result.stderr
    assert links == []                        # refused before the meter was opened: no link was made


def test_set_duplicate_name_refused_before_opening(fake_199c):
    """I3: a repeated NAME silently dropped the first value. It is refused instead, naming the duplicate,
    before the meter is opened."""
    links = fake_199c()
    result = run_cli("-i", "fluke199c", "fluke", "set", "Timebase", "200us", "Timebase", "2ms")
    assert result.exit_code == 2, result.output
    assert "more than once" in result.stderr
    assert "Timebase" in result.stderr
    assert links == []


def test_set_error_after_backup_prints_one_backup_line(manual_199c, monkeypatch):
    """I5: a failure after the backup was written that carries `.backup` but not the path in its message:
    exit 2, the original error on stderr, and exactly one `backup: <path>` line, pointing at the file
    that was saved."""
    port = manual_199c
    ps_seen = []
    original_receive = port._receive_block
    original_command = port._command

    def watch_receive(data):
        original_receive(data)
        if port._block is None:               # the PS block arrived whole
            ps_seen.append(True)

    def garble_readback(line):
        if ps_seen and line.split(" ", 1)[0] == "QS":
            raise RuntimeError("the setup read came back garbled")
        return original_command(line)

    monkeypatch.setattr(port, "_receive_block", watch_receive)
    monkeypatch.setattr(port, "_command", garble_readback)
    result = run_cli("-i", "fluke199c", "fluke", "set", "Timebase", "200us")
    assert result.exit_code == 2, result.output
    assert "the setup read came back garbled" in result.stderr
    backup_lines = [line for line in result.stderr.splitlines() if line.startswith("backup: ")]
    assert len(backup_lines) == 1, result.stderr
    backup = Path(backup_lines[0].removeprefix("backup: "))
    assert backup.exists()


def test_set_ps_refusal_keeps_the_backup_path_once(manual_199c, monkeypatch):
    """I5, second case: the meter refuses the PS (acknowledge 1). The refusal's own message already names
    the backup, so the path appears exactly once on stderr - not twice."""
    port = manual_199c

    def refuse_ps(data):
        port._block = None                    # the block is dropped, as a refusing meter drops it
        port._error_word = sim123._BAD_FORMAT
        port._acknowledge(1)

    monkeypatch.setattr(port, "_receive_block", refuse_ps)
    result = run_cli("-i", "fluke199c", "fluke", "set", "Timebase", "200us")
    assert result.exit_code == 2, result.output
    assert "refused the edited setup" in result.stderr
    assert result.stderr.count("backup: ") == 1, result.stderr
    backup = Path(result.stderr.split("backup: ", 1)[1].strip())
    assert backup.exists()


def test_set_direct_backup_id_is_the_port_the_opener_used(monkeypatch, tmp_path):
    """I7: with --direct, the backup id is built from the target the opener resolved - the registry
    entry's port at the moment it opened the meter. A registry change after the open (a concurrent
    `instruments add` moving the meter to COM10) must not move the backup folder."""
    from metrideck import cli_fluke
    from metrideck.desk.config import DeskConfig
    from metrideck.instruments import registry
    from metrideck.instruments.registry import InstrumentConfig

    registry.add_instrument("fluke199c", "COM9", path=Path(os.environ["METRIDECK_INSTRUMENTS"]))
    config_path = tmp_path / "metrideck.json"
    DeskConfig(captures_dir=tmp_path / "captures", path=config_path).save()
    monkeypatch.setenv("METRIDECK_DESK_CONFIG", str(config_path))

    state = {"port": "COM9"}
    real_load = cli_fluke.load_instruments

    def load(*args, **kwargs):
        return [c for c in real_load(*args, **kwargs) if c.id != "fluke199c"] + \
            [InstrumentConfig("fluke199c", "fluke199c", state["port"])]

    monkeypatch.setattr(cli_fluke, "load_instruments", load)
    port = FakeFluke199CPort(mode="scope")
    port.setup = _MANUAL_199C_RAW
    real = link_module.SerialLink
    opened = []

    def serial_link(name, **kwargs):
        opened.append(name)
        state["port"] = "COM10"               # the registry changes after the opener resolved its port
        return real(name, open_port=lambda *args, **kw: port, **kwargs)

    monkeypatch.setattr(cli_fluke, "SerialLink", serial_link)
    result = run_cli("-i", "fluke199c", "fluke", "--direct", "set", "Timebase", "200us")
    assert result.exit_code == 0, result.output + str(result.exception)
    assert opened == ["COM9"], opened
    backup_line = next(line for line in result.output.splitlines() if line.startswith("backup: "))
    backup = Path(backup_line.removeprefix("backup: "))
    assert backup.exists()
    assert backup.parent == tmp_path / "captures" / "setup-backups" / "fluke199c-COM9"


# ---- fluke samples: the acquisition mode, node 35 (bench 2026-12-17, hardware-notes 199C-7) --------------------

def test_samples_on_a_199c_says_glitch_detect(fake_199c):
    fake_199c()
    result = run_cli("-i", "fluke199c", "fluke", "samples")
    assert result.exit_code == 0, result.output + str(result.exception)
    assert "Acquisition = glitch detect (300 min/max pairs per input)" in result.output


def test_samples_normal_on_a_199c_with_auto_off_writes_node_35(manual_199c):
    result = run_cli("-i", "fluke199c", "fluke", "samples", "normal")
    assert result.exit_code == 0, result.output + str(result.exception)
    assert "Acquisition = normal" in result.output and "backup: " in result.output
    assert {node.id: node.data for node in parse_setup(manual_199c.setup)}[35] == b"\x00"


def test_samples_on_a_199c_in_auto_is_refused_and_nothing_is_sent(fake_199c):
    links = fake_199c()
    result = run_cli("-i", "fluke199c", "fluke", "samples", "normal")
    assert result.exit_code != 0 and "AUTO" in result.output + result.stderr
    port = port_of(links[0])
    assert not [line for line in port.log if line.startswith("PS")]
    assert {node.id: node.data for node in parse_setup(port.setup)}[35] == b"\x80"


def test_samples_full_is_refused_on_a_199c(fake_199c):
    fake_199c()
    result = run_cli("-i", "fluke199c", "fluke", "samples", "full")
    assert result.exit_code == 2
    assert "the 199C has no Full record length" in result.output + result.stderr


def _depth_fixture(name: str) -> bytes:
    return (Path(__file__).parent / "fixtures" / "199c" / name).read_bytes()


def test_capture_of_a_partial_sweep_says_so(manual_199c):
    """Final review: the CLI prints the panel's words for a partial sweep (spec §2), as text and as data."""
    manual_199c.setup = _depth_fixture("qs_normal_100ms.bin")
    manual_199c.traces = {10: _depth_fixture("qw10_partial_100ms.bin")}
    result = run_cli("-i", "fluke199c", "fluke", "capture", "A")
    assert result.exit_code == 0, result.output + str(result.exception)
    assert "partial sweep, 813 of 2400 samples (406.5 ms of 1.2 s)" in result.output
    result = run_cli("--json", "-i", "fluke199c", "fluke", "capture", "A")
    assert result.exit_code == 0, result.output + str(result.exception)
    assert json.loads(result.output)["partial_sweep"] == "813 of 2400 samples (406.5 ms of 1.2 s)"
