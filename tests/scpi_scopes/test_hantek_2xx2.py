"""The Hantek 2C/2D handhelds with the open firmware hantek2xx2-fw: captures, settings, the multimeter, and every way
to reach one."""
from __future__ import annotations

import json
import sys

import numpy as np
import pytest
from click.testing import CliRunner

import metrideck
from metrideck.cli import main
from metrideck.datalog.sources import ScpiScopeSource
from metrideck.errors import DsoError, NoTrigger, ProtocolError, ScopeTimeout
from metrideck.instruments import registry
from metrideck.instruments.scpi_scopes import hantek_2xx2
from metrideck.instruments.scpi_scopes.hantek_2xx2 import DMM_FUNCTIONS, FakeHantek2xx2, Hantek2xx2, parse_frame
from metrideck.records.report import setup_rows
from metrideck.transport import FakeScpiTransport, SerialScpiTransport

from test_lan_scope_sharing import start_service, wait_until  # noqa: F401 - the fixture

MODEL = "hantek-2xx2"


@pytest.fixture
def scope():
    return FakeHantek2xx2.create_driver()


@pytest.fixture
def sim(scope):
    return scope._fake_sim


def sent(scope) -> list[str]:
    return scope.transport.commands


# ---- captures

def test_a_capture_has_the_volts_the_times_and_the_trigger_of_the_scope(scope):
    scope.set_channel(2, vdiv=2.0, offset=-4.0)
    scope.set_timebase(1e-3)
    cap = scope.capture()
    assert (sorted(cap.traces), cap.triggered, cap.fresh) == ([1, 2], True, True)
    for trace in cap.traces.values():
        assert (len(trace.volts), trace.srate, trace.trigger_offset) == (3072, 1e5, 1536)
    assert (cap.ch2.vdiv, cap.ch2.offset, cap.ch2.sample_resolution) == (2.0, -4.0, 0.08)
    assert cap.ch1.vpp() == pytest.approx(2.0, abs=0.08) and cap.ch2.vmax() == pytest.approx(3.3, abs=0.08)
    assert cap.ch1.freq() == pytest.approx(1000, rel=0.01)


def test_the_samples_as_the_documentation_gives_them():
    """Its own example: 0 V is 25 counts below the middle on CH2."""
    raw = (b"4711,2,3,1.0e-05,3072\nCHAN1,0,0,3,1,1.0e-05,-1.536e-02,0,2.0e-02,0,128\n"
           b"CHAN2,0,0,3,1,1.0e-05,-1.536e-02,0,4.0e-02,-25,128\n" + bytes([128, 129, 10]) + bytes([103, 128, 0]))
    frame = parse_frame(raw)
    assert frame[:4] == (4711, 3, 3072, 1e-5)
    driver = Hantek2xx2(FakeScpiTransport(lambda _c: None))
    ch1, ch2 = (driver._trace(ch, *frame.channels[ch], None) for ch in (1, 2))
    np.testing.assert_allclose(ch1.volts, [0, 0.02, -2.36])
    np.testing.assert_allclose(ch2.volts, [0, 1.0, -4.12])
    assert (ch1.trigger_offset, ch2.vdiv, ch2.offset) == (1536, 1.0, -1.0)


@pytest.mark.parametrize("raw", [
    b"", b"NAN", b"4711,1\nCHAN1,0,0,3,1,1e-5,0,0,1,0,128\nabc",
    b"1,1,3,1e-5,3072\nCHAN3,0,0,3,1,1e-5,0,0,1,0,128\nabc",
    b"1,1,3,1e-5,3072\nCHAN1,0,0,3,1,1e-5,0,0,1,0,128\nab",           # a sample is missing
    b"1,1,3,1e-5,3072\nCHAN1,0,0,3,1,1e-5,0,0,1,0,128\nabcd",
    b"1,1,3,0,3072\nCHAN1,0,0,3,1,1e-5,0,0,1,0,128\nabc",
    b"1,1,3,1e-5,3072\nCHAN1,0,1,3,1,1e-5,0,0,1,0,128\nabcdef",       # pairs of minimum and maximum
])
def test_a_block_that_makes_no_sense_is_an_error(raw):
    with pytest.raises(ProtocolError):
        parse_frame(raw)


def test_both_channels_come_in_one_block_and_nothing_is_stopped(scope):
    scope.capture()
    sent(scope).clear()
    scope.capture()
    assert sent(scope).count("WAV:FRAM?") == 1 and "STOP" not in sent(scope)


def test_a_capture_is_newer_than_the_call(scope, sim):
    """The one that the scope holds may have been made before a setting was changed."""
    before = sim.sequence
    scope.capture()
    assert sim.sequence > before
    assert "WAV:SNAP" not in sent(scope)            # it would hide the capture from before if no other comes


def test_without_a_trigger(scope, sim):
    sim.signal = False
    cap = scope.capture()                           # auto sweep: a new capture all the same
    assert (cap.triggered, cap.fresh, cap.ch1.trigger_offset) == (False, True, 0)
    sim.signal = True
    scope.capture()
    sim.signal = False
    scope.set_trigger(mode="NORMAL")
    cap = scope.capture()                           # it waits: this is the one from before
    assert (cap.triggered, cap.fresh, cap.ch1.vpp() > 1, sorted(cap.traces)) == (True, False, True, [1, 2])
    value, why = ScpiScopeSource(scope).read(["ch1.vpp"])["ch1.vpp"]
    assert value is None and "waits for a trigger" in why


def test_a_stopped_scope_gives_what_it_holds_and_stays_stopped(scope, sim):
    scope.stop()
    number = sim.sequence
    assert scope.capture().fresh is False and scope.capture(channels=[2]).fresh is False
    assert (sim.running, sim.sequence) == (False, number)


def test_a_single_capture_ends_the_run(scope, sim):
    scope.single()
    assert scope.capture().fresh is True and sim.running is False
    assert scope.capture().fresh is False


def test_a_slow_capture_is_waited_for_until_it_is_whole(scope, sim):
    scope.set_timebase(0.1)
    sent(scope).clear()
    assert len(scope.capture().ch1.volts) == 3072
    assert sent(scope).count("WAV:FRAM?") == 3


def test_one_that_takes_too_long_is_refused_and_can_be_had_once_stopped(scope, sim):
    scope.set_timebase(1.0)
    with pytest.raises(DsoError, match="takes 31 s.*Stop the scope"):
        scope.capture()
    sim.samples = 1024
    scope.stop()
    cap = scope.capture()
    assert len(cap.ch1.volts) == 1024 and cap.fresh is False


def test_a_slow_capture_that_somebody_stops_does_not_wait_for_the_rest(scope, sim):
    scope.set_timebase(0.1)
    frames = []
    real = sim._frame

    def frame():
        frames.append(1)
        if len(frames) == 2:
            sim.running = False                     # Run/Stop on the instrument
        return real()

    sim._frame = frame
    assert len(scope.capture().ch1.volts) == 1024


def test_a_second_without_a_capture_is_asked_again(scope, sim):
    """`NAN` in place of the block is no error: at 50 ms/div a capture takes longer than the scope waits."""
    real, answers = sim._frame, ["NAN", "NAN"]
    sim._frame = lambda: answers.pop() if answers else real()
    assert scope.capture().fresh is True and not answers


def test_it_does_not_wait_for_ever(scope, sim, monkeypatch):
    sim._frame = lambda: "NAN"
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(hantek_2xx2.time, "monotonic", lambda: next(clock))
    with pytest.raises(ScopeTimeout, match="no whole capture"):
        scope.capture()


def test_a_slow_capture_that_has_only_begun_is_no_capture_from_before(scope, sim, monkeypatch):
    """Until its first part is there, the real firmware says WAIT, as it does without a trigger."""
    scope.set_timebase(0.1)
    real, answers = sim._frame, ["NAN", "NAN"]
    sim._frame = lambda: answers.pop() if answers else real()
    sim._state = lambda: "WAIT"
    cap = scope.capture()
    assert (len(cap.ch1.volts), cap.fresh) == (3072, True)
    sim._frame = lambda: "NAN"
    sim.samples = 500
    clock = iter(range(0, 1000, 2))
    monkeypatch.setattr(hantek_2xx2.time, "monotonic", lambda: next(clock))
    with pytest.raises(NoTrigger, match="no capture from before"):
        scope.capture()


def test_a_capture_that_changes_while_it_is_read_is_read_again(scope, sim):
    scope.set_trigger(mode="NORMAL")
    sim.signal = False
    numbers = iter(["7", "7", "8", "8", "8"])
    real = sim._query
    sim._query = lambda head, text: next(numbers) if head == "WAV:SEQ?" else real(head, text)
    assert scope.capture().fresh is False and next(numbers, None) is None


def test_a_channel_without_a_capture_is_named(scope, sim):
    scope.set_channel(2, enabled=False)
    scope.capture()
    scope.stop()
    scope.set_channel(2, enabled=True)
    with pytest.raises(DsoError, match="no capture of CH2"):
        scope.capture()
    scope.set_channel(2, enabled=False)
    with pytest.raises(DsoError, match="CH2 is off"):
        scope.capture(channels=[2])


def test_fewer_points_over_the_same_time(scope):
    cap = scope.capture(depth=1000)
    assert (len(cap.ch1.volts), cap.ch1.srate, cap.ch1.trigger_offset) == (768, 5e4, 384)
    with pytest.raises(ValueError, match="depth"):
        scope.capture(depth=0)


# ---- settings

def test_the_settings_go_to_the_scope_and_come_back(scope, sim):
    scope.set_channel(2, probe=10, vdiv=0.5, offset=-1.0, coupling="AC", bwlimit="20M")
    scope.set_timebase(2e-3, delay_s=-4e-3)
    scope.set_trigger(source="C2", slope="FALLING", level=0.1, mode="NORMAL")
    st = scope.settings()
    assert sim.ch_state[2] == {"on": True, "vdiv": 0.5, "offset": -1.0, "coupling": "AC", "probe": 10.0, "bwl": "20M"}
    assert (sim.timebase, sim.delay, sim.trig_source, sim.trig_slope) == (2e-3, -4e-3, "CHAN2", "NEG")
    rows = dict(setup_rows(st)[1])
    assert (rows["Trigger source"], rows["Trigger slope"], rows["Trigger level"]) == ("CH2", "falling", "100 mV")
    other = FakeHantek2xx2.create_driver()
    assert other.set_settings(st) == st and other._fake_sim.unknown == sim.unknown == []


@pytest.mark.parametrize("change, says", [
    (lambda s: s.set_channel(1, vdiv=0.3), "nearest is 200 mV"),
    (lambda s: s.set_channel(1, vdiv=20), "to 10 V"),
    (lambda s: s.set_channel(1, vdiv=0.05, probe=10), "from 100 mV to 100 V"),
    (lambda s: s.set_channel(1, probe=5), "probe must be"),
    (lambda s: s.set_channel(1, coupling="HF"), "coupling must be"),
    (lambda s: s.set_channel(1, bwlimit="100M"), "bwlimit must be"),
    (lambda s: s.set_channel(3, enabled=True), r"channel must be 1\.\.2"),
    (lambda s: s.set_timebase(3e-3), "nearest is 2 ms"),
    (lambda s: s.set_timebase(1000), "to 500 s"),
    (lambda s: s.set_timebase(0), "positive"),
    (lambda s: s.set_memory_depth("10k"), "always 3072"),
    (lambda s: s.set_trigger(source="EXT"), "CH1 or CH2"),
    (lambda s: s.set_trigger(slope="UP"), "slope"),
    (lambda s: s.set_trigger(mode="FAST"), "mode"),
])
def test_what_the_scope_would_change_without_a_word_is_refused(scope, sim, change, says):
    before = scope.settings()
    with pytest.raises(ValueError, match=says):
        change(scope)
    assert scope.settings() == before


@pytest.mark.parametrize("change, says", [
    (lambda s: s.set_channel(1, offset=9.0), "offset 9 V: out of range"),
    (lambda s: s.set_trigger(level=-7), "level -7 V: out of range"),
    (lambda s: s.set_timebase(1e-3, delay_s=1), "delay 1 s: out of range"),
    (lambda s: (s.set_channel(2, enabled=False), s.set_channel(1, enabled=False)), "one channel is always on"),
    (lambda s: (s.set_channel(2, enabled=False), s.set_trigger(source=2)), "CH2, which has to be on.*not possible"),
])
def test_what_the_scope_did_not_do_is_an_error(scope, change, says):
    with pytest.raises(DsoError, match=says):
        change(scope)


def test_an_older_error_is_not_taken_for_this_command(scope, sim):
    scope.transport.query("NONSENSE?")
    assert sim.errors
    scope.set_timebase(1e-3)


def test_every_step_that_is_offered_is_taken(scope):
    for value in scope.timebase_choices:
        scope.set_timebase(value)
    for value in scope.vdiv_choices:
        scope.set_channel(1, probe=1 if value < 0.1 else 10, vdiv=value)
    assert (scope.timebase_choices[0], scope.timebase_choices[-1], len(scope.timebase_choices)) == (5e-9, 500.0, 34)


def test_auto_without_a_signal_says_so(scope, sim):
    sim.signal = False
    with pytest.raises(DsoError, match="no signal found"):
        scope.auto()
    assert scope.transport.timeout_ms == 3000


# ---- the multimeter

def test_the_multimeter_reads_and_the_scope_is_stopped_meanwhile(scope, sim):
    with pytest.raises(DsoError, match="multimeter is not selected"):
        scope.read_measurement()
    scope.set_function("vdc")
    m = scope.read_measurement()
    assert (m.value, m.unit, m.mode, m.overload) == (1.234, "V", "VDC", False)
    with pytest.raises(DsoError, match="multimeter is selected"):
        scope.capture()
    scope.run()
    assert scope.capture().fresh is True
    sim.mode = "GEN"
    with pytest.raises(DsoError, match="signal generator is selected"):
        scope.capture()


def test_every_function_has_its_unit(scope):
    units = {}
    for name in DMM_FUNCTIONS:
        scope.set_function(name)
        units[name] = scope.read_measurement().unit
    assert units == {"VDC": "V", "VAC": "V", "MVDC": "V", "RES": "Ω", "CONT": "Ω", "DIODE": "V", "CAP": "F", "ADC": "A",
                     "AAC": "A", "MADC": "A", "MAAC": "A"}
    with pytest.raises(ValueError, match="choose from: VDC"):
        scope.set_function("TEMP")


def test_a_reading_that_is_none(scope, sim):
    scope.set_function("RES")
    sim.reading = None
    m = scope.read_measurement()
    assert (m.value, m.overload) == (None, True)
    sim.reading, sim.relative = 0.5, True
    assert scope.read_measurement().mode == "RES relative"
    sim.hold = True
    with pytest.raises(DsoError, match="held"):
        scope.read_measurement()


def test_the_generator_is_never_touched(scope):
    scope.capture_with_settings()
    scope.set_function("VDC")
    scope.read_measurement()
    scope.run()
    assert not [c for c in sent(scope) if "SOUR:F" in c or "OUTP" in c or "SYST:MODE GEN" in c or "SYST:REM" in c]


def test_the_simulator_knows_every_command_of_the_driver_and_no_other(scope, sim):
    scope.set_channel(1, enabled=True, probe=10, vdiv=0.5, offset=0.1, coupling="AC", bwlimit="FULL")
    scope.set_trigger(source=1, slope="ALTERNATE", level=0.1, mode="AUTO")
    for name in ("run", "stop", "single", "auto", "run"):
        getattr(scope, name)()
    scope.capture_with_settings()
    assert sim.unknown == [] and sim.errors == []
    assert scope.transport.query("CHAN1:SCALLE?") == "NAN" and sim.unknown == ["CHAN1:SCALLE?"]


# ---- live

def asked(scope) -> list[str]:
    return [c for c in sent(scope) if "?" in c]


def test_a_live_frame_takes_three_questions_and_is_the_same_as_a_capture(scope):
    scope.live_frame()
    before = scope._sequence
    sent(scope).clear()
    cap, settings = scope.live_frame()
    assert len(asked(scope)) == 3 and scope._sequence == before + 1
    other, others = scope.capture_with_settings()
    assert settings == others and (cap.fresh, cap.triggered) == (True, True) == (other.fresh, other.triggered)
    for ch in (1, 2):
        assert np.array_equal(cap.traces[ch].volts, other.traces[ch].volts)
        assert cap.traces[ch].vdiv == other.traces[ch].vdiv and cap.traces[ch].srate == other.traces[ch].srate


def test_no_line_is_longer_than_the_firmware_takes(scope):
    scope.capture_with_settings()
    scope.live_frame()
    assert max(len(line) for line in sent(scope)) <= 127


@pytest.mark.parametrize("turn, key, value", [
    (lambda sim: sim.ch_state[1].update(vdiv=2.0), ":CHANnel1:SCALe", "2.0"),
    (lambda sim: sim.ch_state[1].update(coupling="AC"), ":CHANnel1:COUPling", "AC"),
    (lambda sim: setattr(sim, "timebase", 1e-3), ":TIMebase:SCALe", "0.001"),
    (lambda sim: sim.ch_state[2].update(on=False), ":CHANnel2:DISPlay", "OFF"),
])
def test_a_live_frame_has_the_settings_it_was_made_with(scope, sim, turn, key, value):
    """The scope turned a knob while the frame that it sends next was already there, with the settings of before."""
    scope.live_frame()
    sim.sequence, sim.held = sim.sequence + 1, sim._take()
    turn(sim)
    cap, settings = scope.live_frame()
    assert settings[key] == value
    assert sorted(cap.traces) == [ch for ch in (1, 2) if settings[f":CHANnel{ch}:DISPlay"] == "ON"]
    assert cap.ch1.vdiv == float(settings[":CHANnel1:SCALe"])
    assert cap.ch1.srate == pytest.approx(100 / float(settings[":TIMebase:SCALe"]))


def test_live_says_that_a_stopped_scope_has_nothing_new(scope):
    scope.live_frame()
    scope.live_frame()
    scope.stop()
    assert [scope.live_frame()[0].fresh for _ in range(3)] == [False] * 3
    scope.run()
    assert scope.live_frame()[0].fresh


def test_live_while_the_scope_waits_for_a_trigger(scope, sim, monkeypatch):
    scope.set_trigger(mode="NORMAL")
    scope.live_frame()
    scope.live_frame()
    sim.signal = False
    clock = iter(range(1000))
    monkeypatch.setattr(hantek_2xx2.time, "monotonic", lambda: next(clock) * 0.5)
    assert not scope.live_frame()[0].fresh
    sim.signal = True
    assert scope.live_frame()[0].fresh


def test_live_shows_only_whole_captures(scope, sim):
    scope.set_timebase(0.1)
    for _ in range(3):
        cap, _settings = scope.live_frame()
        assert len(cap.ch1.volts) == 3072 and cap.fresh


def test_live_says_that_the_multimeter_is_selected(scope):
    scope.live_frame()
    scope.set_function("VDC")
    with pytest.raises(DsoError, match="the multimeter is selected"):
        scope.live_frame()


def test_after_a_pause_a_live_frame_is_a_capture_as_any_other(scope, monkeypatch):
    scope.live_frame()
    now = hantek_2xx2.time.monotonic()
    monkeypatch.setattr(hantek_2xx2.time, "monotonic", lambda: now + 60)
    sent(scope).clear()
    assert scope.live_frame()[0].fresh and "SYST:MODE?" in sent(scope)


def test_fewer_answers_than_questions_are_an_error():
    scope = Hantek2xx2(FakeScpiTransport(lambda _line: "1;2"))
    with pytest.raises(ProtocolError, match="2 answers to"):
        scope.settings()


# ---- the ways to reach it

class SerialPort:
    """pyserial's port, with the simulator behind it."""

    def __init__(self, handler) -> None:
        self.handler, self.rx, self.dtr = handler, bytearray(), None
        self.timeout = self.write_timeout = 1.0
        self.closed = False

    def open(self) -> None: ...
    def flush(self) -> None: ...

    def close(self) -> None:
        self.closed = True

    def reset_input_buffer(self) -> None:
        self.rx.clear()

    def write(self, data: bytes) -> int:
        for line in data.decode().splitlines():
            reply = self.handler(line)
            if reply is not None:
                self.rx += (reply if isinstance(reply, bytes) else reply.encode()) + b"\n"
        return len(data)

    def read(self, n: int = 1) -> bytes:
        out = bytes(self.rx[:n])
        del self.rx[:n]
        return out

    def read_until(self, eol: bytes = b"\n") -> bytes:
        end = self.rx.find(eol)
        return self.read(len(self.rx) if end < 0 else end + len(eol))


@pytest.fixture
def on_serial(monkeypatch):
    sim, ports = FakeHantek2xx2(), []

    def port():
        ports.append(SerialPort(sim.handle))
        return ports[-1]

    monkeypatch.setitem(sys.modules, "serial", type("M", (), {"Serial": staticmethod(port)}))
    return sim, ports


def test_over_the_serial_port(on_serial):
    sim, ports = on_serial
    with metrideck.open_instrument(MODEL, address="COM7") as scope:
        assert isinstance(scope.transport, SerialScpiTransport) and ports[0].dtr is True
        real, answers = sim._frame, ["NAN"]
        sim._frame = lambda: answers.pop() if answers else real()
        assert scope.capture().fresh is True and not answers
        assert scope.identify().startswith("hantek2xx2-fw,2D72,")
    assert ports[0].closed


def test_another_instrument_on_the_port_is_refused(on_serial):
    sim, ports = on_serial
    sim._one = lambda _text: "OWON,XDM1041,1,V4"
    with pytest.raises(DsoError, match="does not match"):
        metrideck.open_instrument(MODEL, address="COM7")
    assert ports[0].closed
    with pytest.raises(ValueError, match="serial port"):
        Hantek2xx2.open(None)


def test_the_simulator_of_the_firmware_is_reached_over_tcp(loopback_scpi_server):
    sim = FakeHantek2xx2()
    with loopback_scpi_server(sim.handle) as server:
        with Hantek2xx2.open(f"tcp://127.0.0.1:{server.port}") as scope:
            real, answers = sim._frame, ["NAN"]
            sim._frame = lambda: answers.pop() if answers else real()
            assert len(scope.capture().ch1.volts) == 3072 and not answers


def test_through_the_service(start_service):  # noqa: F811
    sim = FakeHantek2xx2()
    start_service(MODEL, sim.handle, port="COM7")
    with Hantek2xx2.open("com7", instrument_id="bench") as scope:
        assert scope.transport.resource_name == "service://bench"
        real, answers = sim._frame, ["NAN"]
        sim._frame = lambda: answers.pop() if answers else real()
        assert scope.capture().fresh is True and not answers
        scope.auto()
        scope.set_function("VDC")
        assert scope.read_measurement().value == 1.234


def test_live_through_the_service(start_service, monkeypatch):  # noqa: F811
    sim, lines = FakeHantek2xx2(), []
    start_service(MODEL, lambda line: (lines.append(line), sim.handle(line))[1], port="COM7")
    with Hantek2xx2.open("com7", instrument_id="bench") as scope:
        scope.live_frame()
        del lines[:]
        cap, settings = scope.live_frame()
        assert len(lines) == 3 and cap.fresh and settings[":CHANnel2:DISPlay"] == "ON"


@pytest.mark.parametrize("how", ["closed", "killed"])
def test_the_service_ends_the_remote_mode_of_a_program_that_leaves(start_service, how):  # noqa: F811
    sim = FakeHantek2xx2()
    start_service(MODEL, sim.handle, port="COM7")
    scope, other = (Hantek2xx2.open("com7", instrument_id="bench") for _ in range(2))
    scope.set_remote_mode(True)
    assert sim.remote and scope.remote_mode and scope.live_frame()[0].fresh
    other.capture()
    other.close()
    assert sim.remote                                       # only the program that turned it on
    scope.close() if how == "closed" else scope.transport._remote._sock.close()
    wait_until(lambda: not sim.remote)


def test_no_remote_mode_through_a_service_that_cannot_end_it(start_service):  # noqa: F811
    sim = FakeHantek2xx2()
    start_service(MODEL, sim.handle, port="COM7")
    with Hantek2xx2.open("com7", instrument_id="bench") as scope:
        scope.transport._remote.features.remove("scpi_on_leave")
        with pytest.raises(DsoError, match="older version"):
            scope.set_remote_mode(True)
        assert not sim.remote and not scope.remote_mode


def test_a_live_frame_in_the_remote_mode_takes_one_question(scope, sim, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(hantek_2xx2.time, "monotonic", lambda: now[0])
    scope.set_remote_mode(True)
    first = scope.live_frame()
    sent(scope).clear()
    cap, settings = scope.live_frame()
    assert asked(scope) == ["WAV:FRAM?"] and cap.fresh and settings == first[1]
    sim.ch_state[1]["vdiv"] = 2.0                           # by another program: the frame shows it
    sim.sequence, sim.held = sim.sequence + 1, sim._take()
    assert float(scope.live_frame()[1][":CHANnel1:SCALe"]) == 2.0
    sim.trig_level = 0.5                                    # the frame does not show this
    assert float(scope.live_frame()[1][":TRIGger:EDGE:LEVel"]) != 0.5
    now[0] += 0.6
    assert float(scope.live_frame()[1][":TRIGger:EDGE:LEVel"]) == 0.5


def test_the_remote_mode(scope, sim):
    scope.set_remote_mode(True)
    assert sim.remote and scope.remote_mode
    scope.transport = FakeScpiTransport(sim.handle)         # as when it goes through a service from now on
    assert not scope.remote_mode
    scope.set_remote_mode(True)
    scope.set_remote_mode(False)
    assert not sim.remote and not scope.remote_mode and sim.unknown == []


def test_the_registry_wants_a_port(tmp_path, monkeypatch):
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    assert registry.add_instrument(MODEL, "com7", id="handheld").port == "COM7"
    with pytest.raises(ValueError, match="invalid port"):
        registry.add_instrument(MODEL, address="tcp://192.168.1.5:5025")
    assert registry._addable_model_for("hantek2xx2-fw,2C72,0,v0.1.0") == MODEL
    assert registry._addable_model_for("Hantek,DSO2D15,0,3.0") is None


def test_the_command_line(tmp_path, monkeypatch):
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path / "svc"))
    registry.add_instrument(MODEL, "COM7", id="handheld")

    def run(*args, code=0):
        result = CliRunner().invoke(main, ["--fake", *args])
        assert result.exit_code == code, result.output
        return result.output

    got = json.loads(run("--json", "-i", "handheld", "capture", "--csv", str(tmp_path / "a.csv")))
    assert (got["points"], got["channels"], got["model"]) == (3072, [1, 2], MODEL)
    assert "vpp" in run("-i", "handheld", "measure", "ch1", "vpp")
    assert "does not wait for the trigger" in run("-i", "handheld", "capture", "--wait", "3", code=2)
    assert "1.234 V" in run("meter", "read", "handheld", "--function", "VDC")
    assert "multimeter is not selected" in run("meter", "read", "handheld", code=2)
    assert "expected ch1..ch2" in run("-i", "handheld", "measure", "ch3", "vpp", code=2)
