"""A 199C in AUTO is no refusal when the caller names a way out (`docs/hardware-notes.md` 199C-6, "Turning AUTO off
remotely"): the write recalls a setup register stored with AUTO off (`RS n`, `AT`), then sends the setup AUTO had
chosen with AUTO off and the change. The simulated meter keeps the real one's AUTO rule (`auto_refuses_writes`), so
a write that skipped the recall would be refused here as on the bench."""
from __future__ import annotations

import json
import time

import pytest

from metrideck.errors import FlukeError, FlukeRejected
from metrideck.instruments.fluke.codec import edit_setup, parse_setup
from metrideck.instruments.fluke.link import Reply
from metrideck.instruments.fluke.scopemeter import PHASE_BEFORE_PS, PHASE_RECALLED, FlukeScopeMeter
from metrideck.instruments.fluke.setup_map_199c import (AUTO_BLOCKER_MESSAGE, decode_reading_slots_199c,
                                                       decode_settings)
from metrideck.instruments.fluke.sim199c import fake_link
from metrideck.instruments.fluke.writable import SetReadbackError

MANUAL = b"\x00"


@pytest.fixture(autouse=True)
def no_pacing(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda seconds: None)


def nodes(raw: bytes) -> dict[int, bytes]:
    return {node.id: node.data for node in parse_setup(raw)}


def meter_in_auto(**port_kwargs) -> tuple[FlukeScopeMeter, object]:
    link = fake_link(mode="scope", auto_refuses_writes=True, **port_kwargs)
    assert nodes(link._port.setup)[115] != MANUAL            # the recorded setup has AUTO on
    return FlukeScopeMeter(link), link._port


def sent(port, since: int) -> list[str]:
    return [line.split(" ")[0] for line in port.log[since:]]


def backups(folder) -> list:
    return sorted(folder.glob("*.fluke-setup.json")) if folder.exists() else []


def test_the_simulated_meter_refuses_an_edited_setup_while_auto_is_on_and_takes_an_identical_one():
    meter, port = meter_in_auto()
    before = port.setup
    edited = edit_setup(before, {111: bytes.fromhex("0000001800")})
    with pytest.raises(FlukeRejected) as refused:
        meter._link.program_setup(edited)
    assert refused.value.ack == 2
    assert port.setup == before                              # a refused block changes nothing
    meter._link.program_setup(before)                        # the same setup is taken
    port.setup = edit_setup(before, {115: MANUAL})
    meter._link.program_setup(edit_setup(port.setup, {111: bytes.fromhex("0000001800")}))
    assert nodes(meter._link.exchange("QS", Reply.SETUP))[111] == bytes.fromhex("0000001800")


def test_without_a_way_out_auto_still_refuses_and_nothing_is_sent(tmp_path):
    meter, port = meter_in_auto(manual_register=15)
    mark = len(port.log)
    with pytest.raises(FlukeError, match=AUTO_BLOCKER_MESSAGE):
        meter.configure_reading("R2", "Hz", tmp_path, source="B")
    assert "RS" not in sent(port, mark) and "PS" not in sent(port, mark)
    assert backups(tmp_path) == []


def test_an_empty_register_is_recalled_refused_and_nothing_changes(tmp_path):
    """The register is not read first (`QS 15` answers the live setup on the bench meter): an empty one is found
    by the meter refusing `RS 15`, and that changes nothing."""
    meter, port = meter_in_auto()
    before, mark = port.setup, len(port.log)
    with pytest.raises(FlukeRejected) as err:
        meter.configure_reading("R2", "Hz", tmp_path, source="B", auto_off_register=15)
    text = str(err.value)
    assert "would not recall setup register 15 to leave AUTO, and was not changed" in text
    assert "turn AUTO off on the meter once (MANUAL) and store that setup in register 15" in text
    assert "Meter menu: Store setup, 15" in text
    assert "QS 15" not in port.log[mark:] and "RS 15" in port.log[mark:]
    assert "PS" not in sent(port, mark)
    assert port.setup == before


def test_a_register_whose_qs_shows_auto_on_is_recalled_and_takes_the_meter_out_of_auto(tmp_path):
    """The bench meter on 2026-12-14: `QS 15` answered the live setup (AUTO on) while register 15 held one with
    AUTO off. Judging the register by `QS 15` refused a way out that worked; it is recalled and judged after."""
    meter, port = meter_in_auto(manual_register=15, qs_shows_live=True)
    assert nodes(meter.setup(15).raw)[115] != MANUAL           # what QS 15 shows: the live setup, AUTO on
    assert nodes(port.stored[15])[115] == MANUAL               # what register 15 holds
    mark = len(port.log)
    result = meter.configure_reading("R2", "V AC", tmp_path, source="B", auto_off_register=15)
    assert result.left_auto == 15
    assert "QS 15" not in port.log[mark:] and "RS 15" in port.log[mark:]
    assert nodes(port.setup)[115] == MANUAL
    assert decode_reading_slots_199c(port.setup)["R2"] == ("B", "V AC")


def test_a_reading_is_set_by_recalling_the_manual_register_then_writing_autos_setup_with_auto_off(tmp_path):
    meter, port = meter_in_auto(manual_register=15)
    port.stored[15] = edit_setup(port.stored[15], {14: bytes.fromhex("0000000400")})   # register's own A range
    auto_setup = port.setup
    mark = len(port.log)

    result = meter.configure_reading("R2", "V AC", tmp_path, source="B", auto_off_register=15)

    assert result.left_auto == 15
    commands = sent(port, mark)
    assert commands.index("RS") < commands.index("AT") < commands.index("PS")
    assert "RS 15" in port.log[mark:]
    after = nodes(port.setup)
    assert after[115] == MANUAL                              # AUTO off, as the MANUAL key leaves it
    assert decode_reading_slots_199c(port.setup) == {"R1": ("A", "V rms"), "R2": ("B", "V AC")}
    # everything else is the setup AUTO had chosen, not the register's (its A range is not taken)
    changed = {n for n, data in nodes(auto_setup).items() if after.get(n) != data}
    assert changed == {52, 115}
    # the backup is the setup the meter had, AUTO on
    (backup,) = backups(tmp_path)
    assert backup == result.backup
    saved = bytes.fromhex(json.loads(backup.read_text(encoding="utf-8"))["raw_hex"])
    assert saved == auto_setup


def test_a_meter_with_auto_off_is_written_as_always_with_no_recall(tmp_path):
    meter, port = meter_in_auto(manual_register=15)
    port.setup = edit_setup(port.setup, {115: MANUAL})
    mark = len(port.log)
    result = meter.configure_reading("R1", "Hz", tmp_path, source="A", auto_off_register=15)
    assert result.left_auto is None
    assert "RS" not in sent(port, mark)
    assert decode_reading_slots_199c(port.setup)["R1"] == ("A", "Hz")


def test_a_setting_is_written_through_auto_the_same_way(tmp_path):
    meter, port = meter_in_auto(manual_register=15)
    mark = len(port.log)
    result = meter.set_settings({"Timebase": "1 ms/div"}, tmp_path, auto_off_register=15)
    assert result.left_auto == 15
    assert result.settings["Timebase"] == "1 ms/div"
    assert decode_settings(port.setup)["Timebase"] == "1 ms/div"
    assert nodes(port.setup)[115] == MANUAL
    commands = sent(port, mark)
    assert commands.index("RS") < commands.index("PS")


def test_a_register_the_meter_will_not_show_is_recalled_anyway_and_takes_the_meter_out_of_auto(tmp_path):
    """The review's finding: the 199C refused `QS 1`-`QS 15` with acknowledge 2, error word 32 ("invalid number
    of parameters") on 2026-12-08, registers that held setups included. That is not "empty": register 15 is
    recalled anyway, and the write goes through."""
    meter, port = meter_in_auto(manual_register=15, qs_registers_refused=True)
    with pytest.raises(FlukeRejected) as unshown:
        meter.setup(15)
    assert (unshown.value.ack, unshown.value.error_word) == (2, 32)
    assert "would not show setup register 15" in str(unshown.value) and "empty" not in str(unshown.value)
    mark = len(port.log)
    result = meter.configure_reading("R2", "V AC", tmp_path, source="B", auto_off_register=15)
    assert result.left_auto == 15
    assert "QS 15" not in port.log[mark:] and "RS 15" in port.log[mark:]
    assert nodes(port.setup)[115] == MANUAL
    assert decode_reading_slots_199c(port.setup)["R2"] == ("B", "V AC")


def test_registers_the_meter_will_not_show_are_listed_as_unshown_not_dropped():
    meter, port = meter_in_auto(manual_register=15, qs_registers_refused=True)
    listed = meter.list_memory_registers()
    assert [entry.register for entry in listed] == list(range(1, 16))
    assert not any(entry.readable for entry in listed)
    port.qs_registers_refused = False                        # the meter answers again: 15 is held, the rest empty
    port.qs_shows_live = True                                # and, as on 2026-12-14, QS 15 answers the live setup
    (held,) = meter.list_memory_registers()
    assert held.register == 15 and not held.readable and held.nodes == 0 and held.settings == {}


def test_a_recall_that_leaves_auto_on_names_the_backup_and_sends_no_change(tmp_path):
    """The register is never checked first, so it is recalled and judged after. One that was stored with AUTO on
    leaves the meter in AUTO with that setup, and the edit is not sent."""
    meter, port = meter_in_auto()
    port.stored[15] = edit_setup(port.setup, {14: bytes.fromhex("0000000400")})   # AUTO on as well
    mark = len(port.log)
    with pytest.raises(SetReadbackError) as err:
        meter.configure_reading("R2", "Hz", tmp_path, source="B", auto_off_register=15)
    assert "did not turn AUTO off, so the change was not sent" in str(err.value)
    assert str(err.value.backup) in str(err.value)
    assert err.value.phase == PHASE_RECALLED
    assert "PS" not in sent(port, mark)
    assert port.setup == port.stored[15]


def test_a_recall_the_meter_refuses_changes_nothing_and_says_so(tmp_path):
    meter, port = meter_in_auto(qs_registers_refused=True)   # register 15 empty, and not shown: RS is refused
    before, mark = port.setup, len(port.log)
    with pytest.raises(FlukeRejected) as err:
        meter.configure_reading("R2", "Hz", tmp_path, source="B", auto_off_register=15)
    assert "would not recall setup register 15 to leave AUTO, and was not changed" in str(err.value)
    assert err.value.phase == PHASE_BEFORE_PS
    assert "PS" not in sent(port, mark)
    assert port.setup == before


def test_a_reading_write_the_meter_takes_as_invalid_is_reported_with_the_backup(tmp_path, monkeypatch):
    """Review finding 2: the reading-slot encodings were read off the front panel and have not been written from
    a PC on the bench. The 199C takes an invalid setup by falling into full AUTO, so a reading write after which
    it reads back in AUTO is reported as that, with the backup of the setup it had."""
    meter, port = meter_in_auto()
    port.setup = edit_setup(port.setup, {115: MANUAL})          # AUTO off: the write goes straight out
    had = port.setup
    receive = port._receive_block

    def falls_into_auto(data: bytes) -> None:
        receive(data)
        if port._block is None:                                 # the whole block was taken: then, as an
            port.setup = edit_setup(port.setup, {115: b"\x1f"})  # invalid setup does on the bench, full AUTO

    monkeypatch.setattr(port, "_receive_block", falls_into_auto)
    with pytest.raises(SetReadbackError) as err:
        meter.configure_reading("R2", "Hz", tmp_path, source="B")
    assert "fell into full AUTO after the R2 (B · Hz) write" in str(err.value)
    assert "has not been bench-run" in str(err.value)
    (backup,) = backups(tmp_path)
    assert err.value.backup == backup and str(backup) in str(err.value)
    assert bytes.fromhex(json.loads(backup.read_text(encoding="utf-8"))["raw_hex"]) == had
