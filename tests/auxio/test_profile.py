"""The description file of an I/O board: what it gives, and what is refused."""
from __future__ import annotations

import copy

import pytest

from metrideck.auxio.profile import load_io_profile, parse_io_profile

from . import rig
from .rig import described, profile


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
    (_changed("inputs", "T Board", to={"unit": "degC"}), "T Board.*name"),
    (_changed("inputs", "value", to={"unit": "degC"}), "value.*name"),
    (_changed("inputs", "fan", to={"unit": "%"}), "fan.*twice"),
    (_changed("format", to=2), "format.*1"),
    (_changed("id", to="Bench Fixture"), "id"),
])
def test_a_file_that_cannot_work_is_refused(data, words):
    with pytest.raises(ValueError, match=words):
        parse_io_profile(data, source="test")
