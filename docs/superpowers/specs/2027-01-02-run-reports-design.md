# Reports of test runs (P4.5)

Status: built on 2027-01-02, on simulators and sample files. Roadmap: Phase 4, P4.5. It builds on the
[run record](2026-12-31-test-plans-and-runner-design.md#the-run-record).

## What it is for

Somebody who was not at the bench opens one file and sees: did the board pass, if not, what was wrong, and can the numbers be trusted.

## Decisions

| | Decision | Why |
| --- | --- | --- |
| 1 | Made from `RunRecord` and the files it names, and from nothing else | It can be made again at any time, also of a run that did not end properly |
| 2 | `metrideck run` writes `report.html` into the folder of the run, always; `--report failed` or `never` changes that | The report is there when it is needed. It takes a fraction of a second |
| 3 | Excel only with `--excel`, or later with `metrideck report RUN` | Most people need one of them, and the HTML file needs no program but a browser |
| 4 | No PDF of its own | A browser prints the page or saves it as a PDF; the page is laid out for that. A PDF library would be a large new dependency |
| 5 | `run_plan` writes none; `write_html(record)` does | A `pytest` run can have hundreds of runs |
| 6 | Charts are SVG, drawn by 160 lines of our own (`records/svg.py`) | One file without scripts, and no Matplotlib, which is optional in MetriDeck |
| 7 | A report that cannot be written is a warning | The exit code says how the run ended, and nothing else |

## What stands where

What nobody may overlook comes right below the verdict: an output that may still be on, a Safe State that was not confirmed, a run
that did not end properly, simulated instruments, a step that passed only when it was repeated. Then what went wrong, every check with
its limits, a chart for each reading of a sweep, the captures and LCR sweeps, guards, outputs, instruments, notes, every step, and the
plan itself.

The workbook has the same numbers as numbers. On its sheet "Readings" everything that was swept has a column of its own, for filters
and pivot tables.

## Rules

- Nothing in a record is taken for HTML or for a formula: names come from files and from people. The page forbids scripts and anything
  from the network.
- A file that is missing or damaged is named in its place. The rest of the report does not depend on it.
- At most 40 charts of captures, those of steps that went wrong first, and the report says how many it left out.
- Colour never stands alone: PASS and FAIL are words, a reading that did not meet its limits is a cross.
- Nothing in `metrideck.runner` has changed for this.

## Not in it yet

- Curves of guards and temperatures over time. The record has only the lowest, highest and last reading. The runner would have to
  write each reading into the journal: after plans have run on real instruments.
- Overlays of failed masks (P4.3), and a button in the Run tab (P4.4).
