"""Tests for tools/release_notes.py: the changelog the release workflow puts on a GitHub release.

The release job publishes to PyPI before it makes the GitHub release, so a tag whose version has no section in
docs/release-notes.md must fail in the verify job, before anything is published; and the section goes on the
release page as it is, where a link relative to docs/ leads nowhere.
"""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOL_PATH = ROOT / "tools" / "release_notes.py"
NOTES = ROOT / "docs" / "release-notes.md"

SAMPLE = """# MetriDeck release notes

## Unreleased

- not yet

## v0.3.1 — Small things

Built on `v0.3.0`.

### New

- one

## v0.3.0 — Bigger things

- older
"""


def _load_tool():
    spec = importlib.util.spec_from_file_location("release_notes", TOOL_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["release_notes"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_section_is_that_versions_text_up_to_the_next_version():
    tool = _load_tool()
    expected = "Built on `v0.3.0`.\n\n### New\n\n- one\n"
    assert tool.section(SAMPLE, "v0.3.1") == expected
    assert tool.section(SAMPLE, "0.3.1") == expected          # the tag or the bare version
    assert tool.section(SAMPLE, "v0.3.0") == "- older\n"     # the last section runs to the end


def test_a_version_with_no_section_is_refused_by_name():
    tool = _load_tool()
    with pytest.raises(LookupError, match=r"v0\.3\.2"):
        tool.section(SAMPLE, "v0.3.2")
    with pytest.raises(LookupError, match=r"v0\.3\b"):
        tool.section(SAMPLE, "v0.3")                          # a prefix of v0.3.1 is not v0.3.1


def test_the_command_prints_the_section_or_fails_with_the_reason(tmp_path, capsys):
    tool = _load_tool()
    notes = tmp_path / "release-notes.md"
    notes.write_text(SAMPLE, encoding="utf-8")
    assert tool.main(["v0.3.1", "--notes", str(notes)]) == 0
    assert capsys.readouterr().out == "Built on `v0.3.0`.\n\n### New\n\n- one\n"
    assert tool.main(["v9.9.9", "--notes", str(notes)]) == 1
    assert "v9.9.9" in capsys.readouterr().err


def test_the_release_notes_have_a_section_for_the_package_version():
    """The version a tag would publish has its changelog written, and nothing in it links relative to docs/."""
    tool = _load_tool()
    version = re.search(r'^version = "([^"]+)"', (ROOT / "pyproject.toml").read_text(encoding="utf-8"),
                        flags=re.M).group(1)
    body = tool.section(NOTES.read_text(encoding="utf-8"), version)
    relative = [link for link in re.findall(r"\]\(([^)]+)\)", body) if not link.startswith(("http", "#"))]
    assert not relative, f"v{version}'s notes link relative to docs/, which a release page cannot follow: {relative}"
