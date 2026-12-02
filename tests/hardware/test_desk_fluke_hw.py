"""The FreeScope window with both real instruments: the Fluke 123 panel's Capture A+B, and the All
instruments bench view's Capture all. The whole file is skipped unless FREESCOPE_FLUKE_PORT names the
meter's port, and like every hardware test it is deselected by default.

Bench wiring (assumed, as in the other Hantek hardware tests): the scope's 5 V / 1 kHz probe-compensation
reference on Hantek CH1 and on the meter's input B, and the scope's built-in generator output on Hantek CH2
and on the meter's input A. The meter's optical cable is on FREESCOPE_FLUKE_PORT, as in docs/hardware-notes.md
(Fluke 123 section), and that port is in the instrument list. The window reaches both instruments through the
running scope service, so close any other FreeScope window, CLI or pytest run that is using either one.

Before the run, on the meter: scope mode (TrendPlot off), A and B on, manual ranging, A about 200-500 mV/div,
timebase 0.5 ms/div (up to 5 ms/div), not on HOLD. Leave the scope as this bench usually has it: running and
triggering on CH1's reference, because Capture all captures it with the settings the window reads from it.
The instrument list should hold only the two instruments of this bench (`freescope-cli instruments list`):
Capture all is checked against every row the list gives the window.

Nothing here changes the meter - the window only ever asks it for a capture - and nothing here changes the
instrument list: it skips if the port is not configured, rather than writing the owner's list. The only thing
changed is the Hantek's generator (1.3 kHz sine at 0.2 V, output on, as in the other Fluke bench tests),
which `preserved()` puts back. Every capture leaves the meter as the driver always does: the window closes its
meter connection and the service closes the port 30 s later, at 1200 baud.

The captures and the window's settings go to a temporary folder, never to the owner's
Documents\\FreeScope\\captures or %APPDATA%\\freescope\\freescope.json.

Run this file on its own, as below: in one pytest run after another hardware file has used the `scope`
fixture, that run holds the Hantek and Capture all skips it.

Run:
    freescope-cli instruments add fluke123 COM6          (once)
    $env:FREESCOPE_FLUKE_PORT="COM6"; $env:QT_QPA_PLATFORM="offscreen"
    python -m pytest -m hardware tests/hardware/test_desk_fluke_hw.py -v
"""
import os
import time

import pytest

from freescope.instruments.registry import HANTEK, load_instruments, normalize_port

PORT = os.environ.get("FREESCOPE_FLUKE_PORT")
if not PORT:
    pytest.skip("set FREESCOPE_FLUKE_PORT (for example COM6) to run the multi-instrument desk bench test",
                allow_module_level=True)

pytestmark = pytest.mark.hardware

# after the skip: the window is Qt, and these helpers are the two-instrument bench test's own
from freescope.desk.instruments_page import BENCH                                    # noqa: E402
from test_fluke123_hw import _need_timebase                                          # noqa: E402
from test_service_fluke_hw import _AMPLITUDE, _peak, _TOLERANCE                      # noqa: E402

_GEN_FREQ = 1.3e3                 # what the other Fluke bench tests put on A at this timebase
_SETTLE_S = 3.0                   # after a generator change, before the first capture
_CATCH_UP_S = 20.0                # then keep capturing this long for the meter to show the new signal
_CAPTURE_WAIT_MS = 120_000        # one capture: the meter's transfer and its save
_READ_WAIT_MS = 30_000            # the panel reading its meter, before Capture A+B is enabled
_BENCH_WAIT_MS = 240_000          # a Capture all: one capture per instrument, in the order of the list


@pytest.fixture(scope="module")
def meter_id():
    """The configured meter FREESCOPE_FLUKE_PORT names ("fluke123" on the owner's bench). The instrument list
    is only read here: adding an entry is the owner's `freescope-cli instruments add`, never this test."""
    port = normalize_port(PORT)
    entry = next((c for c in load_instruments() if c.port == port), None)
    if entry is None:
        pytest.skip(f"no configured meter on {port}: run `freescope-cli instruments add fluke123 {port}` first")
    return entry.id


@pytest.fixture
def tell(request):
    """Write a line to the terminal even while pytest captures output: bench facts to note down."""
    reporter = request.config.pluginmanager.get_plugin("terminalreporter")

    def write(text: str) -> None:
        if reporter is None:
            print(text)
        else:
            reporter.ensure_newline()
            reporter.write_line(text)

    return write


@pytest.fixture
def desk(qtbot, tmp_path, monkeypatch):
    """A real MainWindow against the running service, with its Library and settings in a temp folder.

    It is only closed once every capture has landed: a capture still running at close time asks "close
    anyway?" in a modal box that nobody is there to answer in an offscreen run."""
    from freescope.desk.config import DeskConfig
    from freescope.desk.window import MainWindow

    monkeypatch.setenv("FREESCOPE_DESK_CONFIG", str(tmp_path / "desk.json"))
    config = DeskConfig(captures_dir=tmp_path / "captures", reports_dir=tmp_path / "reports",
                        path=tmp_path / "desk.json")
    win = MainWindow(config)
    qtbot.addWidget(win)
    win.show()
    try:
        yield win
    finally:
        qtbot.waitUntil(lambda: not win.instruments_page.capture_in_progress()
                        and not win.capture_tab.capture_in_progress(), timeout=_CAPTURE_WAIT_MS)
        win.close()
        running = [w for w in win.instruments_page.workers() if w.qthread is not None and w.qthread.isRunning()]
        assert not running, f"{len(running)} meter thread(s) outlived the window"


def _new_records(library, before: set):
    return [r for r in library.list_captures() if r.npz not in before]


def _capture_ab(qtbot, desk, panel):
    """One click on Capture A+B, and the one record it saved. A meter that refuses the capture (TrendPlot on,
    an input off scale) is the bench's to fix, so the run skips with the meter's own words."""
    before = {r.npz for r in desk.library.list_captures()}
    if not panel.capture_ab_button.isEnabled():        # the panel has not been able to use its meter yet
        panel.refresh()                                # Refresh is how a meter panel retries
        qtbot.waitUntil(panel.capture_ab_button.isEnabled, timeout=_READ_WAIT_MS, raiseOnTimeout=False)
    if not panel.capture_ab_button.isEnabled():
        pytest.skip(f"the meter panel will not start a capture: {panel.capture_ab_button.toolTip()}. Close "
                    "anything else that is using the meter, and check the meter is switched on and wired.")
    panel.capture_ab_button.click()
    qtbot.waitUntil(lambda: bool(_new_records(desk.library, before)) or panel.last_failure is not None,
                    timeout=_CAPTURE_WAIT_MS)
    qtbot.waitUntil(lambda: not panel.capture_in_progress(), timeout=_CAPTURE_WAIT_MS)
    new = _new_records(desk.library, before)
    if not new:
        pytest.skip(f"the meter refused Capture A+B: {panel.last_failure}. On the meter: scope mode (TrendPlot "
                    "off), A and B on, manual ranging, A about 200-500 mV/div, not on HOLD.")
    assert len(new) == 1, ("Capture A+B saved " + str(len(new)) + " records, not one: "
                           + ", ".join(str(r.npz.name) for r in new))
    return new[0]


# ---- the tests, in the order they have to run ----------------------------------------------------------

def test_hw_capture_all_one_record_per_instrument(qtbot, desk, meter_id, tell):
    """All instruments -> Capture all: one Library record for every instrument the window has, all of them
    under one group, and one note for the run that names each of them captured.

    This one goes first on purpose: it is the only test here that leaves the scope to the window. Once a test
    has asked for the `scope` fixture, the run holds the Hantek for the rest of the session, and the bench
    would wait its 5 s for that lock and skip the scope's row.
    """
    page = desk.instruments_page
    page.select(BENCH)
    bench = page.bench_page
    ids = list(bench.lanes)
    assert HANTEK.id in ids, f"the bench has no lane for the scope: {ids}"
    assert meter_id in ids, f"the bench has no lane for {meter_id}: {ids}"

    before = {r.npz for r in desk.library.list_captures()}
    bench.capture_button.click()
    qtbot.waitUntil(lambda: not bench.running(), timeout=_BENCH_WAIT_MS)
    manifest = bench.manifest
    assert manifest is not None, "Capture all ended without writing its note"
    assert manifest["instruments"] == ids, manifest

    records = _new_records(desk.library, before)
    assert len(records) == len(ids), (f"Capture all saved {len(records)} records for {len(ids)} instruments: "
                                      f"{bench.note.text()}")
    assert manifest["skipped"] == {}, f"Capture all skipped instruments: {manifest['skipped']}"
    assert set(manifest["captured"]) == set(ids), manifest

    named = {r.npz.name: r for r in records}
    assert set(manifest["captured"].values()) == set(named), (
        "the note does not name the files the Library has: " + str(manifest["captured"]))
    groups = {r.group["id"] for r in records}
    assert groups == {manifest["id"]}, f"the records do not all share one Capture all: {groups}"
    for ident, npz_name in manifest["captured"].items():
        assert (desk.library.dir / npz_name).is_file(), f"{ident}: {npz_name} is not in the Library"
    meter_record = named[manifest["captured"][meter_id]]
    assert meter_record.client == "Fluke 123", f"the meter's record came from {meter_record.client!r}"
    assert meter_record.channels == [1, 2], f"the meter's record has channels {meter_record.channels}, not A and B"

    written = desk.library.group_manifest(manifest["id"])
    assert written == manifest, "the note in the Library is not the one the bench wrote"
    assert written["started"] and written["finished"]
    tell(f"Capture all over {ids}: {bench.note.text()}")


def test_hw_fluke_panel_capture_ab(qtbot, desk, meter_id, scope, tell):
    """Select the meter in the instrument list and click Capture A+B: exactly one record per click, channels
    [1, 2], input A at the generator's frequency and input B at the scope's 1 kHz reference.

    Changes only the Hantek's generator (modulation and burst off, 1.3 kHz sine at 0.2 V, output on), which
    `preserved()` restores whatever happens. The meter is only read. Captures are repeated until A shows the
    new signal, as the other Fluke bench tests do, because the meter answers with the trace it had when the
    generator changed; each attempt must still save exactly one record.
    """
    page = desk.instruments_page
    page.select(meter_id)
    panel = page.panels[meter_id]
    assert not page.bench_page.running(), "the bench started a Capture all nobody asked for"

    with scope.preserved():
        scope.gen.modulate_off()
        scope.gen.burst_off()
        scope.gen.set("sine", _GEN_FREQ, _AMPLITUDE)
        scope.gen.enabled = True
        time.sleep(_SETTLE_S)

        deadline = time.monotonic() + _CATCH_UP_S
        attempts = 0
        while True:
            attempts += 1
            record = _capture_ab(qtbot, desk, panel)
            capture = record.load_capture()
            a = capture.channel(1)
            _need_timebase(a)
            peak = _peak(a)
            if peak is not None and abs(peak - _GEN_FREQ) <= _TOLERANCE * _GEN_FREQ:
                break
            seen = "no peak at all" if peak is None else f"strongest peak {peak:.1f} Hz"
            if time.monotonic() > deadline:
                pytest.fail(f"input A never showed {_GEN_FREQ:g} Hz ({seen}, {a.vpp():.3g} V peak to peak, "
                            f"{attempts} captures). Check that the generator output is wired to the meter's "
                            "input A, that A is about 200-500 mV/div, and that the meter is not on HOLD.")
            time.sleep(1.0)

    assert record.client == "Fluke 123", f"the record says it came from {record.client!r}"
    assert record.channels == [1, 2], f"the record has channels {record.channels}, not A and B"
    assert record.settings.get("Channel 1 label") == "A", \
        f"channel 1 is not labelled A in the record: {record.settings}"

    b = capture.channel(2)
    _need_timebase(b)
    b_freq = b.freq()
    assert b_freq is not None, ("input B does not show two full periods: is the scope's 1 kHz reference wired "
                                "to it, with the whole signal on the screen?")
    assert b_freq == pytest.approx(1.0e3, rel=_TOLERANCE), f"input B is at {b_freq:.1f} Hz, not about 1 kHz"

    tell(f"Capture A+B on {meter_id} ({attempts} capture(s)): A {peak:.1f} Hz (generator {_GEN_FREQ:g} Hz), "
         f"B {b_freq:.1f} Hz, {record.npz.name}")
