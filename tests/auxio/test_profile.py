"""The description file of an I/O board: what it gives, and what is refused."""
from __future__ import annotations

import copy

import pytest

from metrideck.auxio.fields import digits
from metrideck.auxio.profile import io_profile_from_text, load_io_profile, parse_io_profile

from . import rig
from .rig import TEXT, described, profile


def test_the_example_of_the_design():
    p = profile()
    assert list(p.outputs) == ["dut_power", "fan"] and p.goes_safe_by_itself
    k1 = p.outputs["dut_power"]
    assert (k1.safe, k1.when, k1.values) == ("off", "after_power", {"off": "0", "on": "1"})    # bare on/off in YAML
    assert (p.outputs["fan"].safe, p.outputs["fan"].when, p.outputs["fan"].tolerance) == (100.0, "now", 1.0)
    assert (p.settings.baudrate, p.settings.timeout_s, p.settings.reply_timeout_ms) == (115200, 2.0, 500)


@pytest.mark.parametrize("asked, sent", [("on", "K1 1"), ("ON", "K1 1"), (True, "K1 1"), (False, "K1 0")])
def test_a_named_value_goes_into_the_command(asked, sent):
    k1 = profile().outputs["dut_power"]
    assert k1.exchange.render({"value": k1.wire(k1.wanted(asked))}) == sent


@pytest.mark.parametrize("asked, sent", [(40, "FAN 40"), ("40", "FAN 40"), (99.6, "FAN 100")])
def test_a_number_goes_into_the_command(asked, sent):
    fan = profile().outputs["fan"]
    assert fan.exchange.render({"value": fan.wire(fan.wanted(asked))}) == sent


@pytest.mark.parametrize("asked", [101, -1, "nan", float("inf"), "40\nK1 1", "fast", None, True])
def test_nothing_else_ever_gets_into_a_command(asked):
    with pytest.raises(ValueError, match="fan.*0 to 100"):
        profile().outputs["fan"].wanted(asked)


@pytest.mark.parametrize("asked", ["onn", 1, "1", None, "on\nFAN 0"])
def test_a_name_that_the_file_does_not_have(asked):
    with pytest.raises(ValueError, match="dut_power.*off, on"):
        profile().outputs["dut_power"].wanted(asked)


def test_the_parameters_of_an_action():
    move = profile().actions["move"]
    assert move.exchange.render(move.wire(move.wanted({"steps": 200}))) == "MOVE 200"
    for params, words in [({}, "move.*steps"), ({"steps": 9999}, "steps.*-5000 to 5000"),
                          ({"steps": 1, "speed": 2}, "move.*speed")]:
        with pytest.raises(ValueError, match=words):
            move.wanted(params)


def test_a_reply_is_read_by_the_names_in_it():
    reply = profile().reads[0].reply
    assert reply.match("K1=0  FAN=100 T=24.6 LID=0") == {"dut_power": "0", "fan": "100", "t_board": "24.6", "lid": "0"}
    assert reply.match("booting...") is None
    assert reply.render({"dut_power": "1", "fan": "40", "t_board": "24.6", "lid": "0"}) == "K1=1 FAN=40 T=24.6 LID=0"


@pytest.mark.parametrize("text, value, fault", [
    ("24.6", 24.6, None), ("-40", -40.0, None), ("151", None, "range"), ("OPEN", None, "open"),
    ("nan", None, "invalid"), ("inf", None, "invalid"), ("24,6", None, "invalid"), ("", None, "invalid")])
def test_a_probe_gives_a_number_or_a_fault(text, value, fault):
    r = profile().inputs["t_board"].heard(text)
    assert (r.value, r.fault, r.unit) == (value, fault, "degC")


def test_a_reading_in_words():
    p = profile()
    assert [str(p.inputs[name].heard(text)) for name, text in [("t_board", "24.6"), ("lid", "0"), ("t_board", "OPEN"),
                                                              ("lid", "7")]] == [
        "24.6 degC", "closed", "fault: open", "fault: invalid"]


def test_a_number_read_back_counts_within_its_tolerance():
    fan = profile().outputs["fan"]
    assert fan.same(40.9, 40.0) and not fan.same(41.1, 40.0) and not fan.same(None, 40.0)
    outputs = described()["outputs"]
    del outputs["fan"]["tolerance"]
    assert profile(outputs=outputs).outputs["fan"].tolerance == 0.5       # 0.5 % of the range


@pytest.mark.parametrize("text", [TEXT, rig.MODULE])
def test_a_tolerance_as_wide_as_the_range_is_refused(text):
    """Every reading would count as the safe value."""
    outputs = described(text)["outputs"]
    for wide in (25.1, 100, 1e9):
        outputs["fan"]["tolerance"] = wide
        with pytest.raises(ValueError, match="fan: tolerance must be at most 25 here, a quarter of the range from 0 to 100"):
            profile(text, outputs=outputs)
    outputs["fan"]["tolerance"] = 25
    assert profile(text, outputs=outputs).outputs["fan"].tolerance == 25


def test_regex_and_json_replies():
    p = profile(reads=[{"send": "S", "regex": r"^(?P<dut_power>\d);(?P<fan>\d+)$", "example": "1;40"},
                       {"send": "J", "json": True, "channels": ["t_board", "lid"]}])
    assert p.reads[0].reply.match("0;55") == {"dut_power": "0", "fan": "55"}
    assert p.reads[1].reply.match('{"t_board": 24.6, "lid": 1}') == {"t_board": "24.6", "lid": "1"}
    assert p.reads[1].reply.match("not json") is None and p.reads[1].reply.match('{"t_board": 1}') is None


def test_a_board_that_only_prints():
    p = profile(outputs=None, actions=None, identify=None, keepalive=None, reads=[{"reply": "T={t_board} LID={lid}"}])
    assert p.reads[0].send is None and not p.goes_safe_by_itself and not p.outputs


def test_an_output_that_cannot_report_itself():
    data = described()
    data["outputs"]["dut_power"]["readback"] = "none"
    data["reads"] = [{"send": "S", "reply": "FAN={fan} T={t_board} LID={lid}"}]
    p = parse_io_profile(data, source="test")
    assert not p.outputs["dut_power"].readback and p.outputs["fan"].readback


def test_settings_can_be_given_for_one_board():
    p = profile().with_options({"timeout_s": 1, "baudrate": 9600, "keep_outputs_on": True})
    assert (p.settings.timeout_s, p.settings.baudrate, p.settings.reply_timeout_ms) == (1.0, 9600, 250)
    with pytest.raises(ValueError, match="baud_rate.*baudrate"):
        profile().with_options({"baud_rate": 9600})


@pytest.mark.parametrize("changes, words", [
    ({"keepalive": {"send": "ALIVE {timeout_ms}"}}, "keepalive: `reply` is missing.*nobody would notice"),
    ({"safe": {"send": "SAFE"}, "outputs": {"valve": {"send": "V {value}", "values": {"off": 0, "on": 1}, "safe": "off",
                                                      "readback": "none"}}, "reads": [], "inputs": None},
     "safe: `reply` is missing.*valve cannot report itself.*leave `safe` out"),
    ({"pacing_ms": 260}, "pacing_ms must be at most 250 here"),
    ({"pacing_ms": 510, "keepalive": "any"}, "pacing_ms must be at most 500 here"),
    ({"stale_s": 0.9, "reads": [{"reply": "K1={dut_power} FAN={fan} T={t_board} LID={lid}"}]}, "stale_s must be at least 1 here"),
])
def test_settings_that_leave_no_time_or_tell_nothing(changes, words):
    with pytest.raises(ValueError, match=words):
        profile(**changes)


def test_the_longest_pauses_and_the_shortest_time_for_the_next_line():
    assert profile(pacing_ms=250).takes_its_time_s == pytest.approx(4 * 0.25)
    assert profile(pacing_ms=500, keepalive="any").settings.pacing_ms == 500
    assert profile(stale_s=0.1).settings.stale_s == 0.1                 # (it is asked)
    assert profile(stale_s=1, reads=[{"reply": "K1={dut_power} FAN={fan} T={t_board} LID={lid}"}]).settings.stale_s == 1


def test_a_pause_on_a_cable_with_several_modules():
    relays = {f"k{n}": {"coil": 0, "safe": "off", "device_id": n} for n in range(1, 6)}
    assert profile(rig.MODULE, identify=None, outputs=relays, inputs=None, actions=None, pacing_ms=50).settings.pacing_ms == 50
    with pytest.raises(ValueError, match="pacing_ms must be at most 50 here .5 modules"):
        profile(rig.MODULE, identify=None, outputs=relays, inputs=None, actions=None, pacing_ms=51)


def test_many_modules_on_a_slow_cable():
    """At 1200 baud a question with its answer takes 0.2 s. Eight modules, each asked four times in 2 s, would take 6.7 s."""
    relays = {f"k{n}": {"coil": 0, "safe": "off", "device_id": n} for n in range(1, 9)}

    def cable(**changes):
        return profile(rig.MODULE, identify=None, outputs=relays, inputs=None, actions=None, **changes)
    with pytest.raises(ValueError, match="8 modules at 1200 baud.*timeout_s has to be 13.5 or more, or the baudrate higher"):
        cable(baudrate=1200)
    assert cable(baudrate=1200, timeout_s=13.5).settings.timeout_s == 13.5
    assert cable(baudrate=9600).settings.timeout_s == 2.0


def test_a_file_from_disk_knows_where_it_came_from_and_what_it_said(tmp_path):
    path = tmp_path / "fixture.yaml"
    path.write_text(rig.TEXT, "utf-8")
    first = load_io_profile(path)
    assert first.source == str(path) and first.fingerprint == load_io_profile(path).fingerprint
    path.write_text(rig.TEXT.replace("safe: 100", "safe: 80"), "utf-8")
    assert load_io_profile(path).fingerprint != first.fingerprint


def _changed(*path, to):
    """The example with one entry deep inside replaced (`to=...`) or taken out (`to=None`)."""
    data = copy.deepcopy(described())
    where = data
    for key in path[:-1]:
        where = where[key]
    if to is None:
        del where[path[-1]]
    else:
        where[path[-1]] = to
    return data


@pytest.mark.parametrize("data, words", [
    (_changed("reads", 0, "reply", to="FAN={fan} T={t_board} LID={lid}"), "dut_power.*none of the reads.*readback: none"),
    (_changed("reads", 0, "reply", to="K1={dut_power} FAN={fan} T={t_board}"), "lid.*none of the reads"),
    (_changed("identify", to=None), "identify"),
    (_changed("outputs", "fan", "safe", to=None), "fan.*safe"),
    (_changed("outputs", "fan", "safe", to=120), "fan.*0 to 100"),
    (_changed("outputs", "dut_power", "safe", to="maybe"), "dut_power.*off, on"),
    (_changed("outputs", "fan", "when", to="later"), "fan.*when.*now.*after_power"),
    (_changed("outputs", "fan", "max", to=None), "fan.*min.*max"),
    (_changed("timeout_s", to=0.2), "timeout_s.*0.5"),
    (_changed("reply_timeout_ms", to=900), "reply_timeout_ms.*500"),
    (_changed("outputs", "fan", "saef", to=100), "saef.*safe"),
    (_changed("conection", to="tcp"), "conection.*connection"),
    (_changed("connection", to="usb"), "connection.*serial.*tcp"),
    (_changed("outputs", "dut_power", "send", to="K1 {value}\nX"), "dut_power.*line"),
    (_changed("outputs", "dut_power", "send", to="K1 {state}"), "dut_power.*state"),
    (_changed("outputs", "dut_power", "send", to="K1 1"), "dut_power.*value"),
    (_changed("outputs", "fan", "send", to="FAN {value:>9}"), "fan.*format"),
    (_changed("outputs", "dut_power", to={"send": "K1 {value:.0f}", "reply": "OK", "values": {"off": "OFF", "on": "ON"},
                                          "safe": "off"}), "dut_power.*decimals.*number"),
    (_changed("outputs", "dut_power", "values", to={"off": "0", "on": "00"}), "dut_power.*off.*on.*the same"),
    (_changed("outputs", "dut_power", "values", to={"off": "1", "on": "1.0"}), "dut_power.*off.*on.*the same"),
    (_changed("outputs", "dut_power", to={"send": "K1 {value:.0f}", "reply": "OK", "values": {"off": 0.2, "on": 0.4},
                                          "safe": "off"}), "dut_power.*off.*on.*the same"),
    (_changed("inputs", "lid", "values", to={"closed": "0", "open": "0.0"}), "lid.*closed.*open.*the same"),
    (_changed("outputs", "dut_power", "values", to={"off": "0", "OFF": "1"}), "dut_power.*upper and lower case"),
    (_changed("inputs", "lid", "faults", to={"broken": "0"}), "lid.*closed.*broken.*the same"),
    (_changed("reads", 0, "reply", to="{dut_power}{fan} {t_board} {lid}"), "between"),
    (_changed("reads", 0, "reply", to="{dut_power} {fan} {t_bord} {lid}"), "t_bord.*t_board"),
    (_changed("reads", 0, to={"send": "S", "regex": r"^(?P<dut_power>\d)$", "example": "x"}), "example"),
    (_changed("reads", 0, to={"send": "S", "regex": "(", "example": "x"}), "regex"),
    (_changed("actions", "move", "params", "steps", to={"min": 0}), "steps.*min.*max"),
    (_changed("inputs", "t_board", "faults", to={"open": False}), "t_board.*quotes"),
    (described(outputs=None, inputs=None, actions=None, reads=None), "nothing in it: no outputs, no inputs and no actions"),
    (_changed("outputs", "fan", "faults", to={"broken": 40}), "fan.*broken.*'40'.*is also a value from 0 to 100"),
    (_changed("inputs", "t_board", to={"min": -40, "max": 150, "faults": {"open": "85"}}), "t_board.*open.*'85'.*from -40 to 150"),
    (_changed("inputs", "T Board", to={"unit": "degC"}), "T Board.*name"),
    (_changed("inputs", "value", to={"unit": "degC"}), "value.*name"),
    (_changed("inputs", "fan", to={"unit": "%"}), "fan.*twice"),
    (_changed("format", to=2), "format.*1"),
    (_changed("id", to="Bench Fixture"), "id"),
])
def test_a_file_that_cannot_work_is_refused(data, words):
    with pytest.raises(ValueError, match=words):
        parse_io_profile(data, source="test")


# ---- Modbus --------------------------------------------------------------------------------------------------
def test_the_modbus_example_of_the_design():
    p = profile(rig.MODBUS)
    k1, heater, t = p.outputs["dut_power"], p.outputs["heater"], p.inputs["t_sink"]
    assert (k1.values, k1.safe, k1.modbus.table, k1.modbus.address) == ({"off": "0", "on": "1"}, "off", "coil", 0)
    assert (heater.modbus.type, heater.modbus.scale, heater.safe, heater.exchange) == ("uint16", 0.1, 0.0, None)
    assert (t.modbus.table, t.modbus.type, p.inputs["door"].values) == ("input_register", "int16", {"off": "0", "on": "1"})
    assert (p.settings.device_id, p.settings.baudrate, p.identify, p.reads) == (1, 9600, None, ())
    assert not p.goes_safe_by_itself and profile(rig.MODBUS, keepalive="any").goes_safe_by_itself
    over_tcp = profile(rig.MODBUS, connection="modbus-tcp")
    assert over_tcp.settings.default_port == 502 and over_tcp.to_model_description().connection == "tcp"


def test_a_modbus_value_is_what_the_register_can_hold():
    heater = profile(rig.MODBUS).outputs["heater"]
    assert heater.wanted(40.04) == 40.0 and heater.wire(40.0) == "400"
    assert (heater.heard("400").value, heater.heard("1001").fault) == (40.0, "range")
    data = described(rig.MODBUS)
    data["outputs"]["heater"] = {"register": 4, "type": "float32", "min": 0, "max": 1, "tolerance": 0, "safe": 0}
    heater = parse_io_profile(data, source="test").outputs["heater"]
    asked = heater.wanted(0.1)
    assert asked == pytest.approx(0.1) and heater.same(heater.heard(heater.wire(asked)).value, asked)


def test_two_modules_share_one_modbus_file():
    p = profile(rig.MODBUS).with_options({"device_id": 2, "parity": "even"})
    assert (p.settings.device_id, p.settings.parity) == (2, "even")


def test_the_shortest_time_between_two_polls():
    assert profile(rig.MODBUS).settings.min_poll_ms == 100
    assert profile(rig.MODBUS, min_poll_ms=400).settings.min_poll_ms == 400
    assert profile(rig.MODBUS).with_options({"min_poll_ms": 0}).settings.min_poll_ms == 0
    assert profile(rig.MODBUS, timeout_s=0.5).settings.min_poll_ms == 100
    assert profile(rig.MODBUS, min_poll_ms=1000, timeout_s=4).settings.min_poll_ms == 1000
    with pytest.raises(ValueError, match=r"min_poll_ms.*500 here, not 1000.*timeout_s has to be 4 or more"):
        profile(rig.MODBUS, min_poll_ms=1000)       # else one lost message would use up `timeout_s`


def test_a_modbus_identity():
    p = profile(rig.MODBUS, identify={"register": 40, "value": 1234})
    assert (p.identify.at.address, p.identify.value) == (40, 1234.0)


def _modbus(*path, to):
    data = copy.deepcopy(described(rig.MODBUS))
    where = data
    for key in path[:-1]:
        where = where.setdefault(key, {})
    if to is None:
        del where[path[-1]]
    else:
        where[path[-1]] = to
    return data


K1 = ("outputs", "dut_power")
HEATER = ("outputs", "heater")
REGISTER = {"register": 4, "min": 0, "max": 100, "safe": 0}


@pytest.mark.parametrize("data, words", [
    (_modbus(*K1, to={"input_register": 0, "min": 0, "max": 1, "safe": 0}), "dut_power.*input_register.*only be read"),
    (_modbus(*K1, to={"discrete_input": 0, "safe": "off"}), "dut_power.*discrete_input.*only be read"),
    (_modbus(*HEATER, "max", to=10000), "heater.*max.*100000.*uint16.*65535"),
    (_modbus(*HEATER, "min", to=-1), "heater.*min.*-10.*uint16"),
    (_modbus(*HEATER, "max", to=None), "heater.*min and max"),
    (_modbus("outputs", "other", to={"coil": 0, "safe": "off"}), "other.*dut_power.*coil 0"),
    (_modbus("outputs", "other", to={**REGISTER, "register": 3, "type": "uint32"}), "other.*heater.*register 4"),
    (_modbus("actions", "reset", to={"coil": 0}), "reset.*dut_power.*coil 0"),
    (_modbus("reads", to=[{"send": "S", "reply": "K1={dut_power}"}]), "reads.*text"),
    (_modbus("safe", to={"send": "SAFE"}), "safe.*text"),
    (_modbus("error", to="ERR {message}"), "error.*text"),
    (_modbus("eol", to="\r\n"), "eol.*text"),
    (_modbus(*K1, "send", to="K1 {value}"), "dut_power.*send.*text"),
    (_modbus("keepalive", to={"send": "ALIVE", "reply": "OK"}), "keepalive.*any"),
    (_modbus("device_id", to=0), "device_id.*1"),
    (_modbus("device_id", to=248), "device_id.*247"),
    (_modbus("min_poll_ms", to=-1), "min_poll_ms.*at least 0"),
    (_modbus("min_poll_ms", to="slow"), "min_poll_ms.*slow"),
    (_modbus("min_poll_hz", to=2), "min_poll_hz.*did you mean 'min_poll_ms'"),
    (_modbus(*K1, "device_id", to=300), "dut_power.*device_id.*247"),
    (_modbus(*K1, "coil", to=65536), "dut_power.*65535"),
    (_modbus(*HEATER, "register", to=400005), "heater.*65535.*count from 0.*400005.*register: 4"),
    (_modbus(*HEATER, "register", to=-1), "heater.*register.*0 to 65535"),
    (_modbus(*HEATER, "register", to=4.5), "heater.*register.*0 to 65535"),
    (_modbus(*HEATER, "register", to=None), "heater.*coil.*register"),
    (_modbus(*HEATER, "coil", to=3), "heater.*coil and register.*only one"),
    (_modbus(*HEATER, "type", to="uint8"), "heater.*type.*uint16"),
    (_modbus(*HEATER, "scale", to=0), "heater.*scale"),
    (_modbus(*HEATER, "sclae", to=0.1), "sclae.*scale"),
    (_modbus(*K1, "scale", to=0.1), "dut_power.*scale.*register"),
    (_modbus(*K1, "values", to={"off": 0, "on": 2}), "dut_power.*on.*0 to 1"),
    (_modbus(*K1, "min", to=0), "dut_power.*min"),
    (_modbus(*HEATER, to={"register": 4, "values": {"off": 0, "on": "ON"}, "safe": "off"}), "heater.*on.*ON.*uint16"),
    (_modbus(*HEATER, to={"register": 4, "values": {"off": 0, "on": 1}, "scale": 0.1, "safe": "off"}), "heater.*scale"),
    (_modbus("inputs", "t_sink", "faults", to={"open": 40000}), "t_sink.*open.*40000.*int16"),
    (_modbus("outputs", "heater", "faults", to={"broken": 999}), "heater.*broken.*'999'.*is also a value from 0 to 100"),
    (_modbus("actions", "move", to={"register": 9, "params": {"a": {"min": 0, "max": 1}, "b": {"min": 0, "max": 1}}}),
     "move.*one"),
    (_modbus("actions", "move", to={"register": 9}), "move.*value.*params"),
    (_modbus("actions", "move", to={"register": 9, "value": 70000}), "move.*70000.*uint16"),
    (_modbus("identify", to={"register": 40}), "identify.*value"),
    (_modbus("identify", to={"send": "ID?", "reply": "x"}), "identify.*send.*text"),
])
def test_a_modbus_file_that_cannot_work_is_refused(data, words):
    with pytest.raises(ValueError, match=words):
        parse_io_profile(data, source="test")


def test_a_module_that_can_be_asked_nothing_needs_an_identity():
    blind = {"dut_power": {"coil": 0, "safe": "off", "readback": "none"}}
    with pytest.raises(ValueError, match="identify.*nothing.*read"):
        profile(rig.MODBUS, outputs=blind, inputs=None)
    assert profile(rig.MODBUS, outputs=blind, inputs=None, identify={"register": 40, "value": 1234}).outputs


def test_modbus_settings_in_a_text_file():
    with pytest.raises(ValueError, match="device_id.*Modbus"):
        profile(device_id=2)
    with pytest.raises(ValueError, match="min_poll_ms.*Modbus"):
        profile(min_poll_ms=400)
    with pytest.raises(ValueError, match="fan.*coil.*Modbus"):
        parse_io_profile(_changed("outputs", "fan", "coil", to=3), source="test")


def test_a_network_device_may_have_the_number_255():
    assert profile(rig.MODBUS, connection="modbus-tcp", device_id=255).settings.device_id == 255
    with pytest.raises(ValueError, match="device_id.*247"):
        profile(rig.MODBUS, device_id=255)


# ---- found by the review of the Modbus part ----------------------------------------------------------------------
def reads(channel, value: float):
    """What a module says that holds this value as well as it can."""
    return channel.heard(digits(channel.modbus.unpack(channel.modbus.pack(value))))


@pytest.mark.parametrize("word", [-9999.9, 9999.9, 999.9, 1e30, -9999, -999.25, 0.1])
def test_a_fault_in_a_float_register_is_never_a_number(word):
    """The register holds -9999.900390625: as near as it gets to the word of the file."""
    probe = profile(rig.MODBUS, inputs={"t": {"register": 20, "type": "float32", "faults": {"open": word}}}).inputs["t"]
    assert (reads(probe, word).value, reads(probe, word).fault) == (None, "open")
    assert reads(probe, 24.5).value == 24.5


def test_names_and_the_identity_in_a_float_register():
    p = profile(rig.MODBUS, identify={"register": 40, "type": "float32", "value": 1.1},
                inputs={"mode": {"register": 20, "type": "float32", "values": {"slow": 0.1, "fast": 0.2}}})
    assert reads(p.inputs["mode"], 0.2).value == "fast"
    assert p.identify.at.unpack(p.identify.at.pack(1.1)) == p.identify.value
    with pytest.raises(ValueError, match="are the same"):
        profile(rig.MODBUS, inputs={"mode": {"register": 20, "type": "float32", "values": {"a": 0.1, "b": 0.1000000001}}})


def test_the_largest_and_the_smallest_value_of_a_float_register():
    for most in [n / 10 for n in range(1, 100)]:
        v = profile(rig.MODBUS, outputs={"v": {"register": 4, "type": "float32", "min": -most, "max": most, "safe": most}}
                    ).outputs["v"]
        for value in (most, -most):
            assert v.wanted(value) == pytest.approx(value) and v.same(reads(v, value).value, v.wanted(value))
        with pytest.raises(ValueError, match="takes a number"):
            v.wanted(most + 0.001)
        assert reads(v, most + 0.001).fault == "range"


@pytest.mark.parametrize("written, meant", [("00010", 10), ("0100", 100), ("00_10", 10), ("00", 0)])
def test_a_leading_zero_is_refused(written, meant):
    """YAML reads 00010 as 8, and manuals write addresses like that."""
    with pytest.raises(ValueError, match=rf"line 10: {written} has a leading zero.* Write {meant},"):
        io_profile_from_text(rig.MODBUS.replace("coil: 0", f"coil: {written}"), source="test")


def test_a_time_is_not_a_number_to_the_base_of_60():
    """YAML reads 10:00 as 600."""
    with pytest.raises(ValueError, match="10:00.*base of 60.*quotes"):
        io_profile_from_text(rig.TEXT.replace("{ off: 0, on: 1 }", "{ off: 0, on: 10:00 }"), source="test")


def test_a_key_that_stands_twice_is_refused():
    """YAML keeps the last one, and the limits or safe values of the first are gone."""
    with pytest.raises(Exception, match="'inputs' twice"):
        io_profile_from_text(rig.TEXT + "\ninputs: {}\n", source="test")


def test_a_leading_zero_in_the_word_of_a_board():
    with pytest.raises(ValueError, match="line .*leading zero.*quotes"):
        io_profile_from_text(rig.TEXT.replace("{ off: 0, on: 1 }", "{ off: 00, on: 01 }"), source="test")
    p = io_profile_from_text(rig.TEXT.replace("{ off: 0, on: 1 }", '{ off: "00", on: "01" }'), source="test")
    assert p.outputs["dut_power"].values == {"off": "00", "on": "01"}
    assert io_profile_from_text(rig.MODULE, source="test").inputs["t_board"].faults == {"open": "32767"}      # 0x7FFF
