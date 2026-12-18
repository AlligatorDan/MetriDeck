"""Print one version's section of docs/release-notes.md: the changelog the release workflow puts on a GitHub release.

    python tools/release_notes.py v0.3.1                       # to stdout
    python tools/release_notes.py v0.3.1 --out release-body.md # UTF-8 file, for the workflow

Exits 1, naming the version, when the notes have no `## v<version>` section, so a tag without a changelog fails
the release before anything is published.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

NOTES = Path(__file__).resolve().parents[1] / "docs" / "release-notes.md"


def section(text: str, version: str) -> str:
    """The text under `## v<version>` (heading left out), up to the next `## ` heading or the end."""
    version = version[1:] if version.startswith("v") else version
    lines = text.splitlines()
    heading = re.compile(rf"## v{re.escape(version)}(\s|$)")
    start = next((i for i, line in enumerate(lines) if heading.match(line)), None)
    if start is None:
        raise LookupError(f"the release notes have no '## v{version}' section")
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    body = "\n".join(lines[start + 1:end]).strip()
    if not body:
        raise LookupError(f"the release notes' '## v{version}' section is empty")
    return body + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("version", help="the tag or version, e.g. v0.3.1")
    parser.add_argument("--notes", type=Path, default=NOTES, help="the release notes (default: docs/release-notes.md)")
    parser.add_argument("--out", type=Path, help="write the section to this UTF-8 file instead of stdout")
    args = parser.parse_args(argv)
    try:
        body = section(args.notes.read_text(encoding="utf-8"), args.version)
    except LookupError as exc:
        print(f"release_notes: {exc}", file=sys.stderr)
        return 1
    if args.out is not None:
        args.out.write_text(body, encoding="utf-8", newline="\n")
    else:
        sys.stdout.write(body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
