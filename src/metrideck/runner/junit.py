"""A run as JUnit XML, which every CI system reads. A failed limit is a failure; what could not be measured is an error."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

from ..config import atomic_write_text
from ..records.run_record import RunRecord, StepRecord

_NOT_IN_XML = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
_ENDED_WELL = ("PASS", "FAIL", "DONE")


def _text(text: object) -> str:
    return _NOT_IN_XML.sub("?", str(text))


def to_junit(record: RunRecord) -> str:
    """Each step is a test case, and so is the run itself (`run`): a run that did not end well never looks like a pass."""
    suite = ET.Element("testsuite", name=_text(record.plan + (" (simulated)" if record.simulated else "")),
                       timestamp=record.started, time=f"{record.seconds or 0:.3f}")
    properties = ET.SubElement(suite, "properties")
    for name in ("id", "uut", "operator", "verdict", "why", "simulated", "sha256", "version"):
        ET.SubElement(properties, "property", name=name, value=_text(getattr(record, name)))
    if record.sim:
        ET.SubElement(properties, "property", name="sim", value=_text(record.sim))
    if record.trip is not None:
        ET.SubElement(properties, "property", name="trip", value=_text(record.trip.reason))
    for name, role in record.roles.items():
        ET.SubElement(properties, "property", name=f"role.{name}", value=_text(f"{role.instrument} ({role.model}) {role.identity}"))
    counts = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}

    def case(name: str, seconds: float | None) -> ET.Element:
        counts["tests"] += 1
        return ET.SubElement(suite, "testcase", classname=_text(record.plan), name=_text(name), time=f"{seconds or 0:.3f}")

    def mark(where: ET.Element, kind: str, message: str) -> None:
        counts[{"failure": "failures", "error": "errors", "skipped": "skipped"}[kind]] += 1
        ET.SubElement(where, kind, message=_text(message))

    for step in record.steps:
        _step(case(step.name, step.seconds), step, mark)
    whole = case("run", None)
    if record.verdict not in _ENDED_WELL:
        mark(whole, "error", f"{record.verdict}: {record.why}")
    if lines := [*(f"guard: {guard}" for guard in record.guards), *record.notes]:
        ET.SubElement(whole, "system-out").text = _text("\n".join(lines))
    for key, number in counts.items():
        suite.set(key, str(number))
    root = ET.Element("testsuites")
    root.append(suite)
    ET.indent(root)
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def _step(where: ET.Element, step: StepRecord, mark) -> None:
    if step.status == "not_run":
        mark(where, "skipped", "not reached")
    elif step.status == "failed":
        mark(where, "failure", step.why)
    elif step.status in ("error", "aborted", "running"):
        mark(where, "error", step.why or "the run did not end properly")
    lines = [str(value) for value in step.values] + ([f"passed at attempt {step.attempts}"] if step.passed_on_retry else [])
    if lines:
        ET.SubElement(where, "system-out").text = _text("\n".join(lines))


def write_junit(record: RunRecord, path: str | Path) -> None:
    atomic_write_text(Path(path), to_junit(record))
