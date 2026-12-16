"""Tests for the Fluke 190 Series II (2-channel) read-only setup decoder and recording guard."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from metrideck.errors import RecordingWouldStop
from metrideck.instruments.fluke.codec import decode_admin, decode_samples, split_waveform
from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter
from metrideck.instruments.fluke.setup_map_190 import decode_positions, decode_scales, decode_settings
from metrideck.instruments.fluke.sim190 import fake_link

FIXTURES = Path(__file__).parent / "fixtures" / "190-202"


def test_setup_map_190_decodes_real_190_202_qs_fixture():
    raw = (FIXTURES / "qs_scope.bin").read_bytes()
    assert decode_scales(raw) == {1: pytest.approx(2.0), 2: pytest.approx(0.2)}
    assert decode_positions(raw) == {1: pytest.approx(0.0), 2: pytest.approx(-0.8)}
    settings = decode_settings(raw)
    assert settings["A"] == "on"
    assert settings["A coupling"] == "DC"
    assert settings["A bandwidth"] == "Full"
    assert settings["A probe"] == "10:1"
    assert settings["A range"] == "2 V/div"
    assert settings["A position"] == "0.00 div"
    assert settings["B"] == "on"
    assert settings["B coupling"] == "DC"
    assert settings["B bandwidth"] == "Full"
    assert settings["B probe"] == "10:1"
    assert settings["B range"] == "200 mV/div"
    assert settings["B position"] == "-0.80 div"
    assert settings["Timebase"] == "400 µs/div"
    assert settings["Acquisition"] == "glitch detect"
    assert settings["Display"] == "normal"
    assert settings["Trigger type"] == "edge"
    assert settings["Trigger source"] == "A"
    assert settings["Trigger slope"] == "rising"
    assert settings["Trigger level"] == "+1.96 div"
    assert settings["Trigger mode"] == "free run"
    assert settings["Cursors"] == "off"
    assert settings["Cursor source"] == "A"
    assert settings["Cursor readout"] == "T"
    assert settings["View"] == "Scope"
    assert settings["AUTO"] == "on"
    assert settings["Reading 1"] == "A · V rms"
    assert settings["Reading 2"] == "B · V rms"
    assert settings["Reading 3"] == "B · V AC PWM"
    assert settings["Reading 4"] == "A · V peak-to-peak"


def test_190_2ch_set_settings_leaves_auto_directly_and_roundtrips_features(tmp_path):
    from metrideck.instruments.fluke.codec import edit_setup
    from metrideck.instruments.fluke.setup_map_190 import WRITABLE_190
    from metrideck.instruments.fluke.writable import SetReadbackError, SettingUnavailable

    link = fake_link(model="fluke190-2ch", mode="scope")
    port = link._port
    with FlukeScopeMeter(link) as meter:
        assert meter.write_blocker() is None
        assert set(meter.writable_settings()) == set(WRITABLE_190)

        # Fixture starts in AUTO (node 115 = 0x73); set_settings clears node 115 = 0x00 directly!
        res = meter.set_settings(
            {
                "A coupling": "AC",
                "A bandwidth": "20 MHz",
                "A range": "5 V/div",
                "Timebase": "1 ms/div",
                "Acquisition": "normal",
                "Display": "dots",
                "Trigger type": "pulse width",
                "Trigger slope": "dual",
                "Cursors": "vertical",
                "Cursor source": "B",
                "Cursor readout": "1/T",
            },
            tmp_path,
        )
        assert res.backup is not None and res.backup.exists()
        assert res.left_auto is None
        assert res.settings["AUTO"] == "off"
        assert res.settings["A coupling"] == "AC"
        assert res.settings["A bandwidth"] == "20 MHz"
        assert res.settings["A range"] == "5 V/div"
        assert res.settings["Timebase"] == "1 ms/div"
        assert res.settings["Acquisition"] == "normal"
        assert res.settings["Display"] == "dots"
        assert res.settings["Trigger type"] == "pulse width"
        assert res.settings["Trigger slope"] == "dual"
        assert res.settings["Cursors"] == "vertical"
        assert res.settings["Cursor source"] == "B"
        assert res.settings["Cursor readout"] == "1/T"

        # Active cursor readings appear when cursors are enabled
        cur = meter.cursor_readings()
        assert 62 in cur and 72 in cur
        assert cur[62].source == "B" and cur[62].value == pytest.approx(-2.60)
        assert cur[72].value == pytest.approx(2.4e-3)

        # Slow timebase clamps trigger position to 0 div
        res_slow = meter.set_settings({"Timebase": "400 ms/div"}, tmp_path)
        assert res_slow.settings["Timebase"] == "400 ms/div"
        assert res_slow.settings["Trigger position"] == "0.00 div"

        # 1-2-5 values like 500 us/div or 50 ms/div are not on the 190-202's 1-2-4 ladder
        with pytest.raises(ValueError):
            meter.set_settings({"Timebase": "500 µs/div"}, tmp_path)

        # Trigger source Ext is 0x04 and refuses Trigger level
        res_ext = meter.set_settings({"Trigger source": "Ext"}, tmp_path)
        assert res_ext.settings["Trigger source"] == "Ext"
        with pytest.raises(SettingUnavailable):
            meter.set_settings({"Trigger level": "+1.00 div"}, tmp_path)

        # Turning B off is refused while any reading slot (R2, R3) uses B
        with pytest.raises(SettingUnavailable):
            meter.set_settings({"B": "off"}, tmp_path)

        # Meter falling back into AUTO after PS raises SetReadbackError
        orig_recv = port._receive_block

        def fall_to_auto(data: bytes) -> None:
            orig_recv(data)
            if port._block is None:
                port.setup = edit_setup(port.setup, {115: b"\x73"})

        port._receive_block = fall_to_auto
        with pytest.raises(SetReadbackError) as err:
            meter.set_settings({"A coupling": "DC"}, tmp_path)
        assert err.value.setting == "AUTO"


def test_190_2ch_configure_all_four_reading_slots_and_replay(tmp_path):
    from metrideck.instruments.fluke.setup_map_190 import READING_KINDS_190

    link = fake_link(model="fluke190-2ch", mode="scope")
    with FlukeScopeMeter(link) as meter:
        slots = meter.reading_slots_from(meter.setup())
        assert slots == {
            "R1": ("A", "V rms"),
            "R2": ("B", "V rms"),
            "R3": ("B", "V AC PWM"),
            "R4": ("A", "V peak-to-peak"),
        }
        assert len(READING_KINDS_190) == 18

        r1 = meter.configure_reading("R1", "Hz", tmp_path, source="A")
        assert r1.settings["Reading 1"] == "A · Hz"
        assert r1.settings["AUTO"] == "off"

        r3 = meter.configure_reading("R3", "A · Duty cycle +", tmp_path)
        assert r3.settings["Reading 3"] == "A · Duty cycle +"

        r4 = meter.configure_reading("R4", "off", tmp_path)
        assert r4.settings["Reading 4"] == "off"
        assert meter.reading_slots_from(meter.setup())["R4"] is None

        # No-op configure writes nothing
        noop = meter.configure_reading("R1", "Hz", tmp_path, source="A")
        assert noop.backup is None

        # Replay buffer queries, frame jump, and AT exit
        assert meter.replay_status() == (10, 0)
        meter.replay(-2)
        assert meter.replay_status() == (10, -2)
        assert meter.status().display_held is True
        meter.arm()
        assert meter.replay_status() == (10, 0)
        assert meter.status().display_held is False

        with pytest.raises(ValueError):
            meter.replay(1)
        with pytest.raises(ValueError):
            meter.replay(-100)


def test_190_2ch_desk_four_slot_planning_and_validation():
    from metrideck.desk.meter_deck import MeterTileConfig, SLOTS_190_2CH, plan_slots_199c, validate_deck_tiles
    from metrideck.instruments.registry import InstrumentConfig

    cfg = {"f190": InstrumentConfig("f190", "fluke190-2ch", "COM3")}
    four_tiles = [
        MeterTileConfig("f190", "R1", measurement="A · V rms"),
        MeterTileConfig("f190", "R2", measurement="B · V rms"),
        MeterTileConfig("f190", "R3", measurement="A · Hz"),
        MeterTileConfig("f190", "R4", measurement="A · Duty cycle +"),
    ]
    msgs, conflicts = validate_deck_tiles(four_tiles, cfg)
    assert msgs == [] and conflicts == set()

    plan = plan_slots_199c(four_tiles, "f190", slots=SLOTS_190_2CH, setup_map="190-2ch")
    assert plan is not None and set(plan.values()) == set(SLOTS_190_2CH)

    five_tiles = [*four_tiles, MeterTileConfig("f190", "R1", measurement="A · Pulse width +")]
    msgs5, conflicts5 = validate_deck_tiles(five_tiles, cfg)
    assert len(msgs5) == 1 and "at most 4 different readings" in msgs5[0]
    assert conflicts5 == {0, 1, 2, 3, 4}
    assert plan_slots_199c(five_tiles, "f190", slots=SLOTS_190_2CH, setup_map="190-2ch") is None


def test_190_2ch_dmm_api_and_cli(tmp_path):
    from click.testing import CliRunner

    from metrideck.cli import main
    from metrideck.errors import FlukeError
    from metrideck.instruments.fluke.setup_map_190 import DMM_FUNCTIONS_190, parse_dmm_function_190

    assert len(DMM_FUNCTIONS_190) == 11
    assert parse_dmm_function_190("vdc") == "V DC"
    assert parse_dmm_function_190("ohm") == "Ohms"
    assert parse_dmm_function_190("cont") == "Continuity"
    assert parse_dmm_function_190("°c") == "Temp C"
    with pytest.raises(ValueError):
        parse_dmm_function_190("capacitance")

    link = fake_link(model="fluke190-2ch", mode="scope")
    with FlukeScopeMeter(link) as meter:
        # Reading DMM while in Scope mode refuses cleanly
        with pytest.raises(FlukeError, match="not in dedicated DMM mode"):
            meter.dmm_reading()

        # Enable cursors first to verify set_dmm() clears node 70 bit 0x80 automatically
        meter.set_settings({"Cursors": "vertical"}, tmp_path)
        assert meter.settings()["Cursors"] == "vertical"

        # Enter Ohms mode
        res = meter.set_dmm("ohm", tmp_path)
        assert res.settings["View"] == "DMM"
        assert res.settings["Cursors"] == "off"
        assert res.settings["DMM function"] == "Ohms"
        assert res.settings["DMM relative"] == "off"
        assert res.settings["DMM auto-range"] == "on"
        nodes_ohms = {n.id: n.data for n in meter.setup().nodes}
        assert nodes_ohms[66] == bytes.fromhex("0000000103")
        r = meter.dmm_reading()
        assert "absolute" in r and "relative" not in r
        assert r["absolute"].unit == "Ω" and r["absolute"].value == pytest.approx(10.5)

        # Simulate live auto-range changing n67/n66 scale bytes (e.g. open-lead Ohms 0103 -> 0104)
        from metrideck.instruments.fluke.codec import edit_setup
        link._port.setup = edit_setup(
            link._port.setup,
            {66: bytes.fromhex("0000000104"), 67: bytes.fromhex("0103030104")},
        )
        assert decode_settings(meter.setup().raw)["DMM function"] == "Ohms"
        assert meter.set_dmm("Ohms", tmp_path).backup is None  # already in Ohms (even after auto-range)

        # Current clamp with custom probe + relative mode
        res_a = meter.set_dmm("A DC", tmp_path, relative=True, probe="100 mV/A")
        assert res_a.settings["DMM function"] == "A DC"
        assert res_a.settings["DMM probe"] == "100 mV/A"
        assert res_a.settings["DMM relative"] == "on"
        nodes_adc = {n.id: n.data for n in meter.setup().nodes}
        assert nodes_adc[66] == bytes.fromhex("00000010ff")
        r_rel = meter.dmm_reading()
        assert r_rel["absolute"].unit == "A" and r_rel["relative"].value == pytest.approx(0.5)

        # Probe rejected for non-current functions
        with pytest.raises(ValueError, match="only used with current functions"):
            meter.set_dmm("V DC", tmp_path, probe="1 V/A")

        # Configuring a Scope reading while in DMM mode automatically exits DMM back to Scope
        res_scope_r1 = meter.configure_reading("R1", "V rms", tmp_path, source="A")
        assert res_scope_r1.settings["View"] == "Scope"
        assert res_scope_r1.settings["Reading 1"] == "A · V rms"

        # Re-enter DMM, then exit_dmm back to Scope
        meter.set_dmm("Ohms", tmp_path)
        res_out = meter.exit_dmm(tmp_path)
        assert res_out.settings["View"] == "Scope"
        assert meter.exit_dmm(tmp_path).backup is None  # no-op when already in Scope

    # CLI `fluke dmm functions` works offline with JSON
    runner = CliRunner()
    res_cli = runner.invoke(main, ["--json", "fluke", "dmm", "functions"])
    assert res_cli.exit_code == 0, res_cli.output
    assert '"Ohms":' in res_cli.output and '"Diode":' in res_cli.output and '"1 V/A"' in res_cli.output


def test_real_190_202_waveform_and_trend_fixtures_decode_cleanly():
    for name in ("qw10_scope.bin", "qw20_scope.bin"):
        ab, sb = split_waveform((FIXTURES / name).read_bytes(), framing="190",
                                parts=("administration", "sample"))
        admin = decode_admin(ab, framing="190")
        samp = decode_samples(sb, framing="190")
        assert not admin.is_trend and admin.y_unit == "V" and admin.x_unit == "s"
        assert samp.minmax and not samp.triplets and len(samp.values) == 600

    for name, expected_res in (
        ("qw11_trend.bin", 0.01),
        ("qw21_trend.bin", 0.001),
        ("qw51_trend.bin", 0.001),
        ("qw61_trend.bin", 0.1),
    ):
        ab, sb = split_waveform((FIXTURES / name).read_bytes(), framing="190",
                                parts=("administration", "sample"))
        admin = decode_admin(ab, framing="190")
        samp = decode_samples(sb, framing="190", trend=True)
        assert admin.is_trend and admin.y_unit == "V"
        assert admin.y_resolution == pytest.approx(expected_res)
        assert admin.x_resolution == pytest.approx(0.2)
        assert admin.stamp == datetime(2026, 12, 15, 23, 41, 49)
        assert samp.triplets and len(samp.values) == 139 * 3


def test_190_2ch_guards_active_trendplot_recording_and_allows_explicit_stop():
    link = fake_link(model="fluke190-2ch", mode="trend")
    port = link._port
    with FlukeScopeMeter(link) as meter:
        assert meter.trend_active() is True
        assert port.recording is True and port.stopped_by is None

        with pytest.raises(RecordingWouldStop):
            meter.reading("R1")
        with pytest.raises(RecordingWouldStop):
            meter.readings_with_sources()
        with pytest.raises(RecordingWouldStop):
            meter.capture("AB")
        with pytest.raises(RecordingWouldStop):
            meter.trend("R1")
        assert port.recording is True and port.stopped_by is None

        rec = meter.trend("R1", stop_recording=True)
        assert rec.channel == "R1"
        assert rec.meter_start == rec.meter_stamp == datetime(2012, 3, 14, 10, 11, 12)
        assert port.recording is False and port.stopped_by == "QW 11"
