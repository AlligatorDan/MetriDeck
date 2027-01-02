# Masks: is this waveform like the good one? (P4.3)

Status: approved on 2027-01-02. Step 1 (function, command, Python) is built, steps 2 and 3 are not. Roadmap: Phase 4, P4.3.

## What it is for

A capture of a known good board is the reference. A new capture passes if it stays within a band around it, so many volts up and
down and so much time left and right. That finds what numbers like `vpp` and `freq` miss: a dent in a start-up ramp, ringing, a
missing pulse.

```yaml
- id: startup
  capture:
    role: scope
    channels: [1]
    mask:
      ch1: {reference: golden/startup.npz, tol_v: 100 mV, tol_t: 2u}
```

```
metrideck mask CAPTURE --reference golden/startup.npz --ch 1 --tol-v 100m --tol-t 2u
```

```python
scope.check_mask(1, "golden/startup.npz", tol_v=0.1, tol_t=2e-6)      # raises CheckFailed, as scope.check does
result = trace.mask(reference, tol_v=0.1, tol_t=2e-6)                 # .passed, .margin, .outside (from when to when)
```

## Decisions

| | Decision | Why |
| --- | --- | --- |
| 1 | In a plan it is an entry of `capture`, not a step `check_mask` as the roadmap says | `on_fail: retry` then takes a new capture. A step of its own could only judge the same one again |
| 2 | The reference is an ordinary capture file, named relative to the plan | It lies beside the plan in Git. Every capture MetriDeck has saved can be one |
| 3 | Both are laid over each other at the trigger, and never shifted to fit | Shifting would hide that an edge comes too late |
| 4 | `tol_v` has to be given. `tol_t` is at least one sample of the coarser capture, and that is also its default | The trigger is known to a sample only. Less would fail good boards at random |
| 5 | The result is a number, the **margin**: how far the trace stays from the edge of the band, in volts. Below 0 it is outside | It shows a board that only just passes, and fits into records, JUnit and Excel as any other reading |
| 6 | One sample outside is a FAIL | Simple, and a glitch is one sample. Who has more noise takes a larger `tol_v` |
| 7 | The failure picture is an SVG in the report, and with `--svg FILE` from the command line, not a PNG as the roadmap says | The reports draw SVG already, without Matplotlib |

Tried with made-up signals (4,000 points, noise of half an ADC count, a trigger that differs by up to a sample, 1,000 pairs each): with
`tol_t` 0, 905 good square waves of 1,000 fail; with one sample, none. 4 million points take 0.14 s.

## When there is no verdict PASS

The worst would be a pass that means nothing.

| What | Result |
| --- | --- |
| No trigger, a clipped trace, samples without a value | FAIL, with the reason, as for `vpp` |
| The new capture does not cover the whole reference | ERROR. `from` and `to` choose a part: `{from: -10u, to: 50u}` |
| It has fewer samples per second than the reference | ERROR: it could miss what the reference shows |
| Another unit than the reference | ERROR |
| The reference is missing, damaged, clipped or has gaps, or lacks the channel | The plan is refused before anything is switched on |

- What the new capture has beyond the reference is not judged, and the result says from when to when it was.
- With the trigger on `auto`, a signal that never reaches the level is captured at any moment. That fails, and the reason names it.
- A Fluke's min/max capture is judged by its lowest and highest values, not by the middle.

## In the record and the report

- The record has the margin, the tolerances, the reference's name and its SHA-256. A copy of the reference goes into the folder of the
  run, so the report can be made again.
- The report draws the band, the trace over it, and in red what is outside, with the times as text.

## On simulators

The simulated scopes always show the same signal. A simulation file gets `scope.ch1.waveform: golden/startup.npz`, as a reading and as
a fault, so that a plan can be tried with a good and a bad waveform.

## Building it

1. **Function, command and Python**, in `metrideck/mask.py` without Qt, with `trace.mask`, `scope.check_mask`, `metrideck mask` and the
   picture. It does not touch the runner, so it can go to `main` at once.
2. **In plans**: `mask` in `capture`, the refusals, the record, the report, the simulation file. This changes the runner, so it waits
   until the bench session is done and PR #102 is merged.
3. **On the bench**: 20 captures of the Hantek's own generator against the first one. All pass with `tol_t` of one sample, and
   after the amplitude is changed by more than `tol_v`, none does.

## Not in it

- A band drawn by hand, and standard masks (USB, Ethernet).
- A reference made from several good boards, which would also suggest the tolerances.
- "So many samples may be outside".
- The overlay of a reference in the desktop ([planned features](../../planned-features.md)). It will use the same alignment.
