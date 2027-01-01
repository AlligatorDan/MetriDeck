"""A run as JUnit XML: whatever did not end well is a failure or an error there."""
from __future__ import annotations

import xml.etree.ElementTree as ET

import pytest

from metrideck.records.run_record import RunRecord, StepRecord, Value
from metrideck.runner.junit import to_junit, write_junit


def record(verdict: str, *statuses: str, why: str = "because") -> RunRecord:
    return RunRecord(id="r", plan="buck", uut="SN-1", started="2026-12-31T14:30:00+01:00", seconds=2.5, verdict=verdict, why=why,
                     steps=[StepRecord(f"s{n}", "measure", status=s, why=why if s not in ("passed", "done") else "", attempts=1,
                                       seconds=0.5) for n, s in enumerate(statuses)])


def suite(r: RunRecord) -> ET.Element:
    found = ET.fromstring(to_junit(r)).find("testsuite")
    assert found is not None
    for kind in ("failure", "error", "skipped"):
        plural = {"failure": "failures", "error": "errors", "skipped": "skipped"}[kind]
        assert int(found.get(plural)) == len(found.findall(f"testcase/{kind}"))
    assert int(found.get("tests")) == len(found.findall("testcase"))
    return found


@pytest.mark.parametrize("r, failures, errors, skipped", [
    (record("PASS", "done", "passed"), 0, 0, 0), (record("DONE", "done"), 0, 0, 0),
    (record("FAIL", "failed", "not_run"), 1, 0, 1), (record("ERROR", "error", "not_run"), 0, 2, 1),
    (record("ABORTED", "aborted", "not_run"), 0, 2, 1), (record("TRIPPED", "passed"), 0, 1, 0),
    (record("ERROR", "passed"), 0, 1, 0), (record("UNFINISHED", "running"), 0, 2, 0)])
def test_counts(r, failures, errors, skipped):
    found = suite(r)
    assert [int(found.get(k)) for k in ("failures", "errors", "skipped")] == [failures, errors, skipped]


def test_what_it_says():
    r = record("PASS", "passed")
    r.steps[0].attempts, r.steps[0].values = 2, [Value("dmm.vdc", 5.0, "V", 4.9, 5.1, ok=True)]
    r.simulated, r.notes = True, ["a note"]
    found = suite(r)
    assert found.get("name") == "buck (simulated)" and found.get("time") == "2.500"
    assert found.find("testcase[@name='s0']/system-out").text == "dmm.vdc 5 V\npassed at attempt 2"
    assert found.find("testcase[@name='run']/system-out").text == "a note"
    assert found.find("properties/property[@name='uut']").get("value") == "SN-1"


def test_characters_that_xml_does_not_have(tmp_path):
    r = record("FAIL", "failed", why='<"&> Ω \x00\x1b[31m')
    assert suite(r).find("testcase/failure").get("message") == '<"&> Ω ??[31m'
    write_junit(r, tmp_path / "out.xml")
    assert ET.parse(tmp_path / "out.xml").getroot().tag == "testsuites"
