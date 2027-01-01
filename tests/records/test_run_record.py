"""The record of a run and its journal: what cannot be read, or did not end, never looks like a pass."""
from __future__ import annotations

import json
import time
from datetime import datetime

import pytest

from metrideck.records.run_record import (JOURNAL, RECORD, GuardRecord, Journal, RunRecord, StepRecord, TripRecord, Value, new_run_folder,
                                          read_journal)

STARTED = {"event": "run_started", "t": 0.0, "at": "2026-12-31T14:30:00.000+01:00", "id": "r", "plan": "p", "source": "p.yaml",
           "sha256": "0", "uut": "SN", "operator": "", "version": "0.6.0", "simulated": False,
           "roles": [{"name": "dmm", "kind": "meter", "instrument": "owon", "model": "owon-xdm1041"}],
           "steps": [{"name": "vout", "action": "measure", "what": "dmm.vdc", "line": 4, "teardown": False}]}


def ended(**more):
    return {"event": "step_ended", "t": 1.5, "at": "", "step": "vout", "status": "passed", "why": "", "files": [],
            "values": [{"name": "dmm.vdc", "value": 5.0, "unit": "V", "min": 4.9, "max": 5.1, "must_be": None, "ok": True, "why": ""}],
            **more}


def record(*events) -> RunRecord:
    made = RunRecord()
    for event in (STARTED, *events):
        made.take(event)
    return made


def test_from_events():
    r = record({"event": "step_started", "t": 1.0, "at": "", "step": "vout"})
    assert r.verdict == "UNFINISHED" and r.exit_code == 2 and r.step("vout").status == "running"
    r.take(ended())
    assert r.step("vout").seconds == 0.5 and str(r.step("vout").values[0]) == "dmm.vdc 5 V"
    r.take({"event": "something of a later version", "t": 2.0})
    r.take({"event": "run_ended", "t": 2.0, "at": "later", "verdict": "PASS", "why": "", "exit_code": 0})
    assert (r.verdict, r.exit_code, r.seconds) == ("PASS", 0, 2.0)


def test_saved_and_loaded(tmp_path):
    r = record({"event": "step_started", "t": 1.0, "at": "", "step": "vout"}, ended(),
               {"event": "output", "t": 2.0, "name": "rail.CH1", "state": "may_be_on", "detail": "no answer"},
               {"event": "note", "t": 2.0, "text": "Ω"})
    r.folder = tmp_path
    r.save()
    assert RunRecord.load(tmp_path) == r and [o.name for o in r.not_off] == ["rail.CH1"]
    assert json.loads((tmp_path / RECORD).read_text("utf-8"))["format"] == 1


def test_entries_of_a_later_version_are_left_out():
    data = record(ended()).to_json()
    data["new"] = data["steps"][0]["new"] = data["steps"][0]["values"][0]["new"] = 1
    assert RunRecord.from_json(data) == record(ended())


@pytest.mark.parametrize("damage", [
    lambda d: d.update(format=2), lambda d: d.pop("format"), lambda d: d.pop("steps"), lambda d: d["steps"][0].pop("name"),
    lambda d: d.update(roles=[])])
def test_a_damaged_record_is_refused(tmp_path, damage):
    data = record(ended()).to_json()
    damage(data)
    (tmp_path / RECORD).write_text(json.dumps(data), "utf-8")
    with pytest.raises(ValueError):
        RunRecord.load(tmp_path)


@pytest.mark.parametrize("text", ["", "{", "[]", "null"])
def test_a_record_that_is_none(tmp_path, text):
    (tmp_path / RECORD).write_text(text, "utf-8")
    with pytest.raises(ValueError):
        RunRecord.load(tmp_path)


def test_a_folder_that_is_none(tmp_path):
    with pytest.raises(OSError):
        RunRecord.load(tmp_path)
    (tmp_path / JOURNAL).write_text("", "utf-8")
    with pytest.raises(ValueError, match="not the folder of a test run"):
        RunRecord.load(tmp_path)


def test_a_journal_without_a_record_is_unfinished_whatever_it_says(tmp_path):
    lines = [STARTED, ended(), {"event": "run_ended", "t": 2.0, "at": "", "verdict": "PASS", "why": "", "exit_code": 0}]
    (tmp_path / JOURNAL).write_text("".join(json.dumps(x) + "\n" for x in lines) + '{"event": "no', "utf-8")
    assert RunRecord.load(tmp_path).verdict == "UNFINISHED"


def test_passed_on_retry():
    assert StepRecord("a", "measure", status="passed", attempts=2).passed_on_retry
    assert not StepRecord("a", "measure", status="passed", attempts=1).passed_on_retry
    assert not StepRecord("a", "measure", status="failed", attempts=2).passed_on_retry


def test_a_value_as_text():
    assert str(Value("dmm.primary", None, "V", why="overload")) == "dmm.primary no value (overload)"
    assert str(Value("fixture.lid", "open")) == "fixture.lid open"


# ---- the journal -----------------------------------------------------------------------------------------------
def test_the_journal_is_on_the_disk_at_once(tmp_path):
    journal = Journal(tmp_path / JOURNAL)
    journal.add({"event": "note", "text": "Ω"})
    until = time.monotonic() + 30
    while not list(read_journal(tmp_path / JOURNAL)) and time.monotonic() < until:
        time.sleep(0.01)
    assert list(read_journal(tmp_path / JOURNAL)) == [{"event": "note", "text": "Ω"}]      # (it is still open)
    journal.close()
    assert not journal.error


def test_a_disk_that_stalls_does_not_hold_up_the_run(tmp_path, monkeypatch):
    import threading

    from metrideck.records import run_record

    go_on = threading.Event()
    monkeypatch.setattr(run_record.os, "fsync", lambda _fd: go_on.wait(30))
    monkeypatch.setattr(run_record, "_WRITE_WAIT_S", 0.05)
    journal = Journal(tmp_path / JOURNAL)
    began = time.monotonic()
    for number in range(100):
        journal.add({"n": number})
    assert time.monotonic() - began < 10
    journal.close()
    assert "did not take the journal within" in journal.error
    go_on.set()
    journal._thread.join(30)
    assert [e["n"] for e in read_journal(tmp_path / JOURNAL)] == list(range(100))


def test_a_full_disk_is_said(tmp_path, monkeypatch):
    from metrideck.records import run_record

    def full(_fd):
        raise OSError("no space left")
    monkeypatch.setattr(run_record.os, "fsync", full)
    journal = Journal(tmp_path / JOURNAL)
    journal.add({"n": 1})
    journal.close()
    assert journal.error == "the journal cannot be written: no space left"


# ---- the folder -----------------------------------------------------------------------------------------------
def test_folders(tmp_path):
    at = datetime(2026, 12, 31, 14, 30)
    first = new_run_folder(tmp_path / "runs", at, "5 V buck board", "SN-001")
    assert first.name == "2026-12-31_143000_5 V buck board_SN-001" and first.is_dir()
    assert new_run_folder(tmp_path / "runs", at, "5 V buck board", "SN-001").name == first.name + "_2"
    assert new_run_folder(tmp_path / "runs", at, "a", "").name == "2026-12-31_143000_a"


@pytest.mark.parametrize("name", ["../../x", "a/b\\c", 'q:"*?<>|', "x" * 300, "dot. ", "a\nb"])
def test_a_name_stays_in_the_folder(tmp_path, name):
    folder = new_run_folder(tmp_path / "runs", datetime(2026, 12, 31), name, name)
    assert folder.is_dir() and folder.parent == tmp_path / "runs" and folder.resolve().parent == (tmp_path / "runs").resolve()


def test_guards_and_a_trip_are_kept(tmp_path):
    record = RunRecord(id="x", verdict="TRIPPED", folder=tmp_path, sim="good.yaml",
                       guards=[GuardRecord("fixture.t_board", "THERMAL_TRIP", max=80.0, count=3, first=25.0, last=95.0, lowest=25.0,
                                           highest=95.0, shown_in="degC")],
                       trip=TripRecord("THERMAL_TRIP", "fixture.t_board", "95 degC", 95.0, "degC", 12.5))
    record.save()
    assert RunRecord.load(tmp_path) == record and str(record.guards[0]) == "fixture.t_board 25 to 95 degC"


def test_a_record_of_v0_6_0_has_none(tmp_path):
    data = RunRecord(id="x").to_json()
    for key in ("guards", "trip", "sim"):
        del data[key]
    found = RunRecord.from_json(data)
    assert found.guards == [] and found.trip is None and found.sim == ""
