"""The Fluke 123 model, driven through a real `SerialLink` against the simulated meter. Time is
simulated, as in test_link.py: `time.sleep` only advances a clock."""
import json
import os
import subprocess
import sys
import time
import types
from datetime import datetime, timedelta
from importlib.resources import files
from pathlib import Path

import numpy as np
import pytest

import metrideck
from metrideck.errors import FlukeRejected, ProtocolError
from metrideck.instruments.fluke import Fluke123, f123
from metrideck.instruments.fluke.codec import decode_epson
from metrideck.instruments.fluke.f123 import READING_FIELDS, MeterStatus
from metrideck.instruments.fluke.sim123 import FakeFluke123Port

from .wire import sent_lines

SIM = files("metrideck.instruments.fluke") / "sim_data/123"
MAIN_SUB = ["A.main", "A.sub", "B.main", "B.sub"]


def recorded_readings(mode):
    return json.loads((SIM / f"qm_{mode}.json").read_text(encoding="utf-8"))


class SimClock:
    def __init__(self):
        self.now, self.sleeps = 1000.0, []

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def monotonic(self):
        return self.now


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    sim = SimClock()
    monkeypatch.setattr(time, "sleep", sim.sleep)
    monkeypatch.setattr(time, "monotonic", sim.monotonic)
    return sim


@pytest.fixture
def meter():
    with Fluke123.open(None, fake=True) as model:
        yield model


@pytest.fixture
def trend_meter():
    with Fluke123.open(None, fake=True, fake_mode="trend") as model:
        yield model


def port_of(model):
    return model._link._port


# ---- open, identity, close ----------------------------------------------------------------------------

def test_identity_and_firmware(meter):
    assert meter.MODEL == "Fluke 123"
    assert meter.identity == (SIM / "id.txt").read_text(encoding="ascii").strip()
    assert meter.firmware == "V02.04"


def test_interface_version(meter):
    assert meter.interface_version() == "V1.0"              # the sim's line: CV was not recorded
    assert port_of(meter).log[-1] == "CV"


def test_wrong_model_link_refused():
    link = types.SimpleNamespace(identity="FLUKE 192B;V01.00;2009-01-12;English")
    with pytest.raises(ProtocolError, match="FLUKE 192B"):
        Fluke123(link)


def test_open_needs_a_port_unless_fake():
    with pytest.raises(ValueError, match="port"):
        Fluke123.open(None)


def test_open_a_real_port_uses_a_serial_link(monkeypatch):
    port, opened = FakeFluke123Port(), []

    def serial_class(name, baud, **kwargs):
        opened.append(name)
        return port

    monkeypatch.setitem(sys.modules, "serial", types.SimpleNamespace(Serial=serial_class))
    with Fluke123.open("COM6") as model:
        assert model.firmware == "V02.04" and port.meter_baud == 19200
    assert opened == ["COM6"]
    assert port.meter_baud == 1200 and not port.is_open


@pytest.mark.parametrize("mode", ["scope", "trend"])
def test_fake_mode_reaches_the_simulator(mode):
    with Fluke123.open(None, fake=True, fake_mode=mode) as model:
        assert port_of(model).mode == mode


def test_leaving_the_context_closes_the_link_even_on_an_error():
    with pytest.raises(RuntimeError), Fluke123.open(None, fake=True) as model:
        port = port_of(model)
        raise RuntimeError("boom")
    assert port.meter_baud == 1200 and not port.is_open


def test_neither_metrideck_nor_the_model_needs_pyserial():
    code = ("import sys; sys.modules['serial'] = None\n"             # makes `import serial` fail
            "import metrideck\n"
            "from metrideck.instruments.fluke import Fluke123\n"
            "with Fluke123.open(None, fake=True) as meter: print(meter.firmware)\n")
    env = {**os.environ, "PYTHONPATH": str(Path(metrideck.__file__).parents[1])}
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "V02.04"


# ---- status -------------------------------------------------------------------------------------------

def test_status_flags_from_recorded_word(meter):
    assert meter.status() == MeterStatus(
        word=13416, flags=["AutoRanging", "Battery connected", "Power adapter connected", "Triggered",
                           "Instrument on"],
        triggered=True, on=True, remote=False)
    assert port_of(meter).log[-1] == "IS"


def test_status_bits_are_read_individually(meter):
    port_of(meter).replies["IS"] = b"16\r"
    status = meter.status()
    assert (status.remote, status.triggered, status.on, status.flags) == (True, False, False, ["Remote"])


@pytest.mark.parametrize("line", [b"\r", b"on\r", b"-1\r"])
def test_unreadable_status_is_a_protocol_error(meter, line):
    port_of(meter).replies["IS"] = line
    with pytest.raises(ProtocolError, match="IS"):
        meter.status()


def test_error_word(meter):
    assert meter.error_word() == (0, "no error")
    port_of(meter).replies["ST"] = b"12\r"
    assert meter.error_word() == (12, "parameter out of range; not valid in the meter's present state")


# ---- readings -----------------------------------------------------------------------------------------

def test_reading_fields_are_the_documented_qm_numbers():
    suffixes = ["main", "sub", "max", "avg", "min", "max_time", "avg_time", "min_time"]
    assert list(READING_FIELDS.items()) == [(f"{channel}.{suffix}", first + i)
                                            for channel, first in (("A", 11), ("B", 21))
                                            for i, suffix in enumerate(suffixes)]


def test_reading_returns_the_recorded_value(meter):
    assert meter.reading("B.main") == float(recorded_readings("scope")["21"])
    assert port_of(meter).log[-1] == "QM 21"


def test_reading_raises_what_the_meter_answers(meter):
    with pytest.raises(FlukeRejected) as e:
        meter.reading("A.max")
    assert (e.value.command, e.value.ack, e.value.error_word) == ("QM 13", 2, 0)


def test_unknown_reading_name_is_refused_before_sending(meter):
    port = port_of(meter)
    before = list(port.log)
    with pytest.raises(ValueError, match="C.main"):
        meter.reading("C.main")
    with pytest.raises(ValueError, match="C.main"):
        meter.readings(["A.main", "C.main"])
    assert port.log == before


def test_reading_retries_a_spurious_rejection(meter):
    port = port_of(meter)
    port.reject_next = [1]                                  # seen on the real meter in TrendPlot
    assert meter.reading("A.main") == float(recorded_readings("scope")["11"])
    assert port.log.count("QM 11") == 2


def test_readings_scope_mode(meter):
    recorded = recorded_readings("scope")
    values = meter.readings()
    assert list(values) == MAIN_SUB
    assert values == {name: float(recorded[str(READING_FIELDS[name])]) for name in MAIN_SUB}
    port_of(meter).replies["QM 22"] = b"9.9E+37\r"          # not recorded: the meter's "no reading"
    values = meter.readings()
    assert values["B.sub"] is None and values["B.main"] == float(recorded["21"])


def test_readings_trend_mode_adds_stats(trend_meter):
    recorded = recorded_readings("trend")
    values = trend_meter.readings()
    assert list(values) == list(READING_FIELDS)
    assert values == {name: float(recorded[str(number)]) for name, number in READING_FIELDS.items()}
    assert values["A.max_time"] == 21730.0


def test_readings_of_named_fields_only(meter):
    port = port_of(meter)
    before = len(port.log)
    assert list(meter.readings(name for name in ("B.main", "A.main"))) == ["B.main", "A.main"]
    assert port.log[before:] == ["QM 21", "QM 11"]          # no TrendPlot probe


def test_readings_tolerates_missing_fields(meter):
    port_of(meter)._readings["scope"]["22"] = None          # the sim answers a null with ack 2
    values = meter.readings()
    assert values["B.sub"] is None
    assert all(values[name] is not None for name in ("A.main", "A.sub", "B.main"))
    assert meter.readings(["A.max", "A.main"])["A.max"] is None


def test_readings_does_not_hide_other_rejections(meter):
    port = port_of(meter)
    port.reject_next = [1, 1, 1, 1]                         # still refused after the link's retries
    with pytest.raises(FlukeRejected) as e:
        meter.readings(["A.main"])
    assert e.value.ack == 1 and port.log.count("QM 11") == 4


def test_readings_retries_a_spurious_rejection(meter):
    port = port_of(meter)
    port.reject_next = [1, 1]
    assert meter.readings(["A.main"]) == {"A.main": float(recorded_readings("scope")["11"])}
    assert port.log.count("QM 11") == 3


def test_trend_active(meter, trend_meter):
    assert meter.trend_active() is False
    assert trend_meter.trend_active() is True
    assert port_of(meter).log.count("QM 13") == 1           # ack 2 is final: no resend


def test_trend_active_retries_a_spurious_rejection(trend_meter):
    port = port_of(trend_meter)
    port.reject_next = [1, 1]
    assert trend_meter.trend_active() is True
    assert port.log.count("QM 13") == 3


def test_trend_active_does_not_take_another_rejection_for_off(trend_meter):
    port_of(trend_meter).reject_next = [4, 4, 4, 4]
    with pytest.raises(FlukeRejected) as e:
        trend_meter.trend_active()
    assert e.value.ack == 4


# ---- actions ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("action, command", [
    (lambda m: m.auto_set(), "AS"),
    (lambda m: m.arm(), "AT"),
    (lambda m: m.force_trigger(), "TA"),
    (lambda m: m.keypad(True), "GR"),
    (lambda m: m.keypad(False), "GL"),
    (lambda m: m.clear_memory(), "CM"),
    (lambda m: m.store_setup(1), "SS 1"),
    (lambda m: m.store_setup(10), "SS 10"),
], ids=["AS", "AT", "TA", "GR", "GL", "CM", "SS1", "SS10"])
def test_actions_send_expected_commands(meter, action, command):
    port = port_of(meter)
    before = len(port.log)
    action(meter)
    assert port.log[before:] == [command]


@pytest.fixture
def ports(monkeypatch):
    """Every simulated meter port opened from here on."""
    from metrideck.instruments.fluke import sim123
    made = []

    class RecordedPort(sim123.FakeFluke123Port):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr(sim123, "FakeFluke123Port", RecordedPort)
    return made


def test_power_off_goes_to_1200_baud_then_sends_gd_and_closing_sends_nothing_more():
    with Fluke123.open(None, fake=True) as meter:
        port = port_of(meter)
        meter.power_off()
        assert port.log[-3:] == ["PC 1200", "IS", "GD"] and not port.powered and port.meter_baud == 1200
    assert port.log[-1] == "GD" and port.ignored == [] and not port.is_open


def test_switch_on_speaks_to_a_meter_that_is_off_without_identifying_it(ports):
    assert Fluke123.switch_on(None, fake=True) is None
    (port,) = ports
    assert port.log == ["SO"] and port.ignored == [] and port.powered
    assert port.baudrate == 1200 and not port.is_open


def test_switch_on_can_stay_open_and_then_identifies_the_meter_normally(ports):
    with Fluke123.switch_on(None, fake=True, stay_open=True) as meter:
        (port,) = ports
        assert port.log[0] == "SO" and port.log[1] == "ID" and port.meter_baud == 19200
        assert meter.identity.startswith("FLUKE 123") and meter.status().on
    assert port.meter_baud == 1200 and not port.is_open


def test_switch_on_closes_the_port_when_the_meter_does_not_answer(ports, monkeypatch):
    from metrideck.errors import ScopeTimeout
    from metrideck.instruments.fluke import sim123
    original = sim123.FakeFluke123Port.__init__

    def deaf(self, *args, **kwargs):
        original(self, *args, **{**kwargs, "meter_baud": 19200})
    monkeypatch.setattr(sim123.FakeFluke123Port, "__init__", deaf)
    with pytest.raises(ScopeTimeout, match="power adapter"):
        Fluke123.switch_on(None, fake=True)
    assert not ports[0].is_open


def test_switch_on_needs_a_port_unless_fake():
    with pytest.raises(ValueError, match="serial port is required"):
        Fluke123.switch_on(None)


@pytest.mark.parametrize("action, command", [(lambda m: m.default_setup(), "DS"),
                                             (lambda m: m.reset(), "RI")], ids=["DS", "RI"])
def test_default_setup_and_reset_send_expected_commands(meter, action, command):
    port = port_of(meter)
    before = len(port.log)
    action(meter)
    assert port.log[before] == command


def test_recall_setup_brings_back_the_stored_setup(meter):
    port = port_of(meter)
    meter.store_setup(4)
    stored, port.setup = port.setup, b""
    meter.recall_setup(4)
    assert port.log[-1] == "RS 4" and port.setup == stored


def test_a_refused_action_raises(meter):
    port_of(meter).reject_next = [2]
    with pytest.raises(FlukeRejected) as e:
        meter.auto_set()
    assert e.value.command == "AS"


@pytest.mark.parametrize("register", [0, 11, -1, 1.5, "1", 1.0, True])
def test_register_range_checked_before_sending(meter, register):
    port = port_of(meter)
    port.log.clear()
    with pytest.raises(ValueError, match="1 to 10"):
        meter.store_setup(register)
    with pytest.raises(ValueError, match="1 to 10"):
        meter.recall_setup(register)
    assert port.log == []


@pytest.mark.parametrize("resets_baud", [False, True])
@pytest.mark.parametrize("method, command", [("default_setup", "DS"), ("reset", "RI")])
def test_default_setup_and_reset_resync(clock, method, command, resets_baud):
    with Fluke123.open(None, fake=True) as meter:
        port, times = port_of(meter), []
        port.reset_resets_baud = resets_baud                # the manual says both
        port.writes.clear()
        write = port.write
        port.write = lambda data: (times.append(clock.now), write(data))[1]
        clock.sleeps.clear()
        getattr(meter, method)()
        meter.auto_set()
        lines = [(times[position], data) for position, data in sent_lines(port.writes)]
        by_name = {data.strip(b"\x11\r"): at for at, data in lines if data.startswith(b"\x11")}
        assert by_name[b"ID"] >= by_name[command.encode("ascii")] + 2.0 - 1e-6     # nothing while it settles
        assert [data for _, data in lines if data.startswith(b"\x11")][-1] == b"\x11AS\r"
        assert by_name[b"AS"] > by_name[b"ID"]
        assert sum(abs(seconds - 2.0) < 1e-6 for seconds in clock.sleeps) == 1     # one settle, not two
        assert port.meter_baud == 19200 and port.log[-1] == "AS"


def test_a_refused_reset_does_not_wait_or_resync(meter, clock):
    port = port_of(meter)
    port.reject_next = [2]
    clock.sleeps.clear()
    with pytest.raises(FlukeRejected):
        meter.reset()
    assert 2.0 not in clock.sleeps and port.log[-2:] == ["RI", "ST"]


@pytest.mark.parametrize("resets_baud", [False, True])
def test_ctrl_c_during_the_reset_settle_still_leaves_1200(clock, monkeypatch, caplog, resets_baud):
    interrupts = [KeyboardInterrupt]            # Ctrl-C once, part-way into the 2 s settle

    def interrupted(seconds):
        if abs(seconds - 2.0) < 1e-6 and interrupts:
            clock.sleep(0.5)
            raise interrupts.pop()
        clock.sleep(seconds)

    with pytest.raises(KeyboardInterrupt), Fluke123.open(None, fake=True) as meter:
        port = port_of(meter)
        port.reset_resets_baud = resets_baud
        port.writes.clear()
        times = []
        write = port.write
        port.write = lambda data: (times.append(clock.now), write(data))[1]
        monkeypatch.setattr(time, "sleep", interrupted)
        meter.reset()
    lines = [(times[position], data) for position, data in sent_lines(port.writes)]
    sent_at = next(t for t, data in lines if data == b"\x11RI\r")
    assert all(t >= sent_at + 2.0 - 1e-6 for t, data in lines if data != b"\x11RI\r")   # the settle was waited out
    assert port.meter_baud == 1200 and not port.is_open
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_open_closes_the_port_when_the_model_refuses_the_link(monkeypatch):
    closed = []

    class Link:
        identity = "FLUKE 192B;V01.00"

        def __init__(self, port):
            pass

        def open(self):
            pass

        def close(self):
            closed.append(True)

    monkeypatch.setattr(f123, "SerialLink", Link)
    with pytest.raises(ProtocolError):
        Fluke123.open("COM6")
    assert closed == [True]


# ---- clock --------------------------------------------------------------------------------------------

def test_clock_joins_date_and_time(meter):
    assert meter.clock() == datetime(1995, 1, 1, 6, 2, 19)  # as recorded in rd_rt.json
    assert port_of(meter).log[-3:] == ["RD", "RT", "RD"]


@pytest.mark.parametrize("after", ["RD", "RT"])
def test_clock_read_across_midnight_pairs_date_and_time(meter, monkeypatch, after):
    port = port_of(meter)
    port.clock = datetime(2026, 11, 30, 23, 59, 59)
    execute = port._execute

    def tick(name, argument):
        reply = execute(name, argument)
        if name == after and port.clock.day == 30:      # midnight passes right after this command
            port.clock = datetime(2026, 12, 1, 0, 0, 1)
        return reply

    monkeypatch.setattr(port, "_execute", tick)
    assert meter.clock() == datetime(2026, 12, 1, 0, 0, 1)


@pytest.mark.parametrize("command, line", [("RD", b"1995,1\r"), ("RD", b"1995,13,1\r"),
                                           ("RT", b"6,2,x\r"), ("RT", b"25,0,0\r")])
def test_unreadable_clock_is_a_protocol_error(meter, command, line):
    port_of(meter).replies[command] = line
    with pytest.raises(ProtocolError, match="clock"):
        meter.clock()


def test_sync_clock_writes_and_returns_previous(meter):
    port = port_of(meter)
    port.clock = datetime(1995, 1, 1)
    now = datetime(2026, 11, 29, 20, 5, 9, 750000)
    assert meter.sync_clock(now) == datetime(1995, 1, 1)
    assert port.log[-2:] == ["WD 2026,11,29", "WT 20,5,9"]
    assert meter.clock() == now.replace(microsecond=0)


def test_sync_clock_defaults_to_the_local_time(meter):
    earliest = datetime.now().replace(microsecond=0)
    meter.sync_clock()
    assert earliest <= meter.clock() <= datetime.now() + timedelta(seconds=1)


# ---- screenshots --------------------------------------------------------------------------------------

def recorded_screen():
    return decode_epson((SIM / "qp0.bin").read_bytes())


def test_screenshot_is_the_recorded_screen(meter):
    image = meter.screenshot()
    assert image.shape == (240, 240) and image.dtype == bool
    assert np.array_equal(image, recorded_screen())
    assert port_of(meter).log[-1] == "QP 0,0"


def test_screenshot_retries_a_spurious_rejection(meter):
    port = port_of(meter)
    port.reject_next = [1, 1]
    assert np.array_equal(meter.screenshot(), recorded_screen())
    assert port.log.count("QP 0,0") == 3


def test_screenshot_png_written(meter, tmp_path):
    path = meter.save_screenshot(tmp_path / "screen.png")
    assert path == tmp_path / "screen.png"
    assert path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert list(tmp_path.iterdir()) == [path]
    pytest.importorskip("PySide6")
    from PySide6.QtGui import QImage
    read_back = QImage(str(path))
    assert (read_back.width(), read_back.height()) == (240, 240)
    ink = [[read_back.pixelColor(x, y).value() == 0 for x in range(240)] for y in range(240)]
    assert np.array_equal(ink, recorded_screen())            # black ink on white, the right way up


@pytest.mark.parametrize("given, written", [("shot", "shot.png"), ("shot.PNG", "shot.PNG"),
                                            ("bench.v2", "bench.v2.png")])
def test_screenshot_path_gets_png_only_if_missing(meter, tmp_path, given, written):
    path = meter.save_screenshot(str(tmp_path / given))      # a str is as good as a Path
    assert path == tmp_path / written
    assert [entry.name for entry in tmp_path.iterdir()] == [written]


def test_short_screen_reply_refused(meter, tmp_path):
    port_of(meter).truncate_next_reply = True
    with pytest.raises(ProtocolError, match="screen transfer incomplete"):
        meter.save_screenshot(tmp_path / "screen.png")
    assert port_of(meter).log[-1] == "QP 0,0"
    assert list(tmp_path.iterdir()) == []


def break_the_write(monkeypatch):
    real = os.fdopen

    def fdopen(fd, mode="r", *args, **kwargs):
        handle = real(fd, mode, *args, **kwargs)
        write = handle.write

        def failing(data):
            write(data[:len(data) // 2])
            raise OSError(28, "No space left on device")

        handle.write = failing
        return handle

    monkeypatch.setattr(os, "fdopen", fdopen)


def test_a_failed_screenshot_save_keeps_the_earlier_file_and_leaves_no_temp_file(meter, tmp_path, monkeypatch):
    path = tmp_path / "screen.png"
    path.write_bytes(b"the earlier file")
    break_the_write(monkeypatch)
    with pytest.raises(OSError) as e:
        meter.save_screenshot(path)
    assert e.value.errno == 28
    assert path.read_bytes() == b"the earlier file"
    assert list(tmp_path.iterdir()) == [path]


def test_a_failed_screenshot_save_to_a_new_name_leaves_nothing(meter, tmp_path, monkeypatch):
    break_the_write(monkeypatch)
    with pytest.raises(OSError):
        meter.save_screenshot(tmp_path / "new")
    assert list(tmp_path.iterdir()) == []


def test_screenshot_to_a_missing_folder_is_refused_before_any_qp_is_sent(meter, tmp_path):
    port = port_of(meter)
    before = len(port.log)
    with pytest.raises(FileNotFoundError, match="does not exist"):
        meter.save_screenshot(tmp_path / "absent" / "screen.png")
    assert port.log[before:] == []


def test_screenshot_to_a_folder_is_refused_before_any_qp_is_sent(meter, tmp_path):
    (tmp_path / "shot.png").mkdir()
    port = port_of(meter)
    before = len(port.log)
    with pytest.raises(IsADirectoryError):
        meter.save_screenshot(tmp_path / "shot.png")
    assert port.log[before:] == []


@pytest.mark.parametrize("call, command", [("status", "IS"), ("interface_version", "CV"), ("clock", "RD")])
def test_read_only_queries_retry_a_spurious_refusal(meter, call, command):
    port = port_of(meter)
    port.reject_next = [1]
    getattr(meter, call)()
    assert port.log.count(command) >= 2 and "ST" not in port.log[-4:]


def test_error_word_is_never_asked_twice(meter):
    port = port_of(meter)
    port.log.clear()
    meter.error_word()
    assert port.log == ["ST"]
