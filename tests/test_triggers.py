import pytest

from hantek_dso2000 import NoTrigger, Scope


@pytest.fixture
def s():
    return Scope.open(fake=True)


def _writes(scope):
    return [c for c in scope.transport.log if "?" not in c.split(" ", 1)[0]]


def test_pulse_sets_subsettings_then_mode(s):
    out = s.trigger.pulse(source=1, polarity="positive", when="greater", width=400e-6, level=2.5)
    assert out["mode"] == "pulse" and s.trigger.mode == "pulse"
    assert out["width"] == pytest.approx(4e-4) and out["source"] == 1 and out["when"] == "greater"
    assert _writes(s)[-1].startswith(":TRIGger:MODE")


def test_every_mode_method_returns_its_mode(s):
    calls = {
        "slope": lambda t: t.slope_time(when="less", time=20e-6, high=4.0, low=1.0),
        "timeout": lambda t: t.timeout(time=400e-6, level=2.5),
        "interval": lambda t: t.interval(edge="falling", when="greater", time=1e-3),
        "runt": lambda t: t.runt(polarity="negative", when="less", time=1e-6, high=3.0, low=1.0),
        "video": lambda t: t.video(standard="pal", sync="line", line=600),
        "pattern": lambda t: t.pattern(ch1="high", ch2="any"),
        "uart": lambda t: t.uart(condition="data", baud=9600, width=8, data=0x55, parity="even"),
        "lin": lambda t: t.lin(condition="id", baud=19200, id=33, data=[1, 2], idle="low"),
        "can": lambda t: t.can(condition="data_id", baud=500_000, id=0x123, dlc=2, data=[0x12, 0x34]),
        "i2c": lambda t: t.i2c(scl=1, sda=2, condition="data", address=0x50, data=[9] * 8),
        "spi": lambda t: t.spi(clk=1, data_source=2, edge="falling", width=16, data=0xBEEF, mask=0xFFFF),
    }
    for mode, call in calls.items():
        assert call(s.trigger)["mode"] == mode
        assert s.trigger.mode == mode


def test_pattern_keeps_the_other_channel(s):
    s.trigger.pattern(ch1="low", ch2="high")
    out = s.trigger.pattern(ch1="any")
    assert (out["ch1"], out["ch2"]) == ("any", "high")


def test_edge_resets_mode(s):
    s.trigger.uart(data=0x55)
    out = s.trigger.edge(level=1.0)
    assert out["mode"] == "edge" and s.trigger.mode == "edge"


@pytest.mark.parametrize("call", [
    lambda t: t.uart(width=7, data=200),             # data must fit the width
    lambda t: t.uart(data=256),
    lambda t: t.uart(baud=0),
    lambda t: t.spi(width=8, data=0x1FF),
    lambda t: t.spi(width=8, mask=0x100),
    lambda t: t.video(standard="ntsc", line=600),
    lambda t: t.lin(id=64),
    lambda t: t.can(data=[1, 2, 3, 4, 5]),
    lambda t: t.can(dlc=0),
    lambda t: t.i2c(data=[256]),
    lambda t: t.i2c(data=[0] * 9),
    lambda t: t.i2c(address=128),
    lambda t: t.pulse(source=3),
    lambda t: t.pulse(when="sometimes"),
    lambda t: t.pulse(width="3u"),
    lambda t: t.timeout(time=20.0),
    lambda t: t.pattern(ch1="up"),
])
def test_invalid_arguments_rejected_before_sending(s, call):
    before = len(_writes(s))
    with pytest.raises(ValueError):
        call(s.trigger)
    assert len(_writes(s)) == before


def test_uart_data_checked_against_the_scopes_current_width(s):
    s.trigger.uart(width=5)
    with pytest.raises(ValueError, match="width"):
        s.trigger.uart(data=40)


def test_window_mode_has_no_method(s):
    assert not hasattr(s.trigger, "window")


def test_holdoff(s):
    s.trigger.holdoff = 1e-6
    assert s.trigger.holdoff == pytest.approx(1e-6)
    with pytest.raises(ValueError):
        s.trigger.holdoff = 20


def test_force_keeps_running_and_capture_is_still_fresh(s):
    s.trigger.force()
    assert s.running
    assert s.capture().fresh


def test_force_releases_one_frame_while_waiting_for_a_trigger(s):
    s.ch2.enabled = True
    s.trigger.edge(source=2, level=0.5)          # CH2 flat: Normal sweep waits forever
    s.trigger.sweep = "normal"
    t = s.transport
    t.write("PRIVate:WAVeform:DATA:ALL?")
    assert len(t.read_raw()) == 11               # empty packet: no frame yet
    s.trigger.force()
    t.write("PRIVate:WAVeform:DATA:ALL?")
    assert len(t.read_raw()) > 128               # the forced frame


def test_force_inside_preserved_restores_running(s):
    with s.preserved():
        s.trigger.force()
    assert s.running


def test_get_reports_active_mode_settings(s):
    s.trigger.uart(baud=9600, data=0x55)
    g = s.trigger.get()
    assert g["mode"] == "uart" and g["settings"]["baud"] == 9600 and g["settings"]["data"] == 0x55
    assert "holdoff" in g


def test_get_reports_bus_data_as_list(s):
    s.trigger.can(data=[0x12, 0x34])
    assert s.trigger.get()["settings"]["data"][:2] == [0x12, 0x34]


def test_bus_data_bytes_written_per_index(s):
    s.trigger.can(data=[0x12, 0x34])
    assert s.transport.query(":TRIGger:CAN:DATA? 1") == str(0x34)


def test_mode_change_restored_by_preserved(s):
    with s.preserved():
        s.trigger.i2c(address=0x50, data=[1, 2, 3])
    assert s.trigger.mode == "edge"
    assert s.transport.query(":TRIGger:IIC:DATA? 2") == "255"


def test_non_edge_mode_without_signal_in_normal_sweep_raises_no_trigger(s):
    s.ch2.enabled = True
    s.trigger.pulse(source=2)
    s.trigger.sweep = "normal"
    with pytest.raises(NoTrigger):
        s.capture(timeout_s=0.5)


@pytest.mark.parametrize("when,width,fires", [("greater", 400e-6, True), ("greater", 600e-6, False),
                                              ("less", 600e-6, True), ("less", 400e-6, False),
                                              ("equal", 500e-6, True), ("not_equal", 500e-6, False)])
def test_fake_pulse_condition_on_the_ch1_square(s, when, width, fires):
    s.trigger.pulse(source=1, when=when, width=width, level=2.5)
    s.trigger.sweep = "normal"
    if fires:
        s.capture(timeout_s=0.5)
    else:
        with pytest.raises(NoTrigger):
            s.capture(timeout_s=0.5)


def test_force_then_capture_waits_for_a_real_trigger(s):
    s.ch2.enabled = True
    s.trigger.edge(source=2, level=0.5)               # CH2 flat
    s.trigger.sweep = "normal"
    s.trigger.force()
    with pytest.raises(NoTrigger):                    # capture() re-arms, as on hardware
        s.capture(timeout_s=0.5)


def test_levels_are_per_source_and_restored_with_the_source(s):
    s.trigger.uart(source=2, level=1.6)               # CH2's UART level
    s.trigger.uart(source=1, level=0.0)               # CH1's UART level; source back on CH1
    with s.preserved():
        s.trigger.uart(source=2, level=1.0)
    assert s.trigger.mode_settings("uart")["source"] == 1
    assert s.trigger.mode_settings("uart")["level"] == pytest.approx(0.0)


def test_fake_keeps_a_level_per_source(s):
    t = s.transport
    t.write(":TRIGger:SPI:SCL:SOURce CHANnel1"); t.write(":TRIGger:SPI:ALEVel 1.0")
    t.write(":TRIGger:SPI:SCL:SOURce CHANnel2"); t.write(":TRIGger:SPI:ALEVel 2.0")
    t.write(":TRIGger:SPI:SCL:SOURce CHANnel1")
    assert float(t.query(":TRIGger:SPI:ALEVel?")) == pytest.approx(1.0)
