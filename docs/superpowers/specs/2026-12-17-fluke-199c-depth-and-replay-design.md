# Fluke 199C capture depth and a Replay row: design

Date: 2026-12-17. Status: proposed, awaiting the owner's approval.

## Intent

The owner wants more points from the Fluke 199C so that MetriDeck's own analysis (edges, pulses, runts, period
outliers, histograms, spectrum) has real data to work on. Today every 199C capture is 300 min/max pairs of 8 bits,
and the analysis runs on their midpoints. The owner also wants the meter's Replay buffer (the last screens the meter
drew) usable from the desktop app, on the 199C and on the 190 Series II (two inputs).

## What the bench settled (2026-12-17)

The facts below were measured on the owner's 199C (`V08.04`, COM6) by a throwaway probe; the raw replies,
screenshots and journal are in `.superpowers/sdd/2026-12-17-fluke-199c-depth/` (gitignored; `findings.md` there is
the full write-up). The meter was restored to its starting setup afterwards.

- **Node 35 is the acquisition mode, as on the 190-202:** `80` glitch detect (what the meter had, and what full
  AUTO sets), `00` normal, `40` smooth. `00` and `40` are taken by `PS` (AUTO off) and read back.
- With `00` or `40`, `QW 10` / `QW 20` answer **signed 16-bit single samples** (format `0x82`), which MetriDeck's
  `190` framing already decodes. 0.625 mV per count at 2 V/div; the real vertical step is at least 4x finer than the
  8-bit pairs.
- **The count follows the timebase** (12 divisions): 300 at 5 ns/div, 600 at 20 ns, 1,500 at 50 ns, **3,000** at
  100 ns and from 500 ns to 5 µs/div, **1,200** at 200 ns/div (reproducible), **2,400** from 10 µs to 20 ms/div.
  Download 0.5 s to 3.4 s per input at 19200 baud, inside the link's 10 s `QW` deadline.
- **From about 100 ms/div the reply is the sweep in progress:** `QW` sends only what the current sweep has drawn
  (690, 1,235, 405 of 2,400 at 100 ms/div). `HO` freezes that part (A 645 and B 652 samples in one hold), and the
  earlier sweep still visible on the screen is not sent. Single shot cannot be set by `PS` (it reads back "on
  trigger").
- **Replay works on the 199C:** `RP` answers `<screens>,<index>` (`22,0`), `RP -n` selects a past screen and holds
  the display (IS bit 256), `QW` then sends that complete screen, and `AT` returns to live. A replayed screen comes
  back as **300 8-bit pairs even with glitch detect off**: Replay keeps the screen, not the deep trace.
- Not available in plain scope mode: `QW 12/13/22/23/30` (envelope, reference, math); `RS 1001` is refused.
- ScopeRecord (node 84 = `81`, 30,000 pairs) works but is out of scope here (see Non-goals).

## Goals

1. A 199C capture can be up to 3,000 16-bit samples per input, chosen from the desktop app's **Depth** control and
   from `metrideck fluke samples`, with the meter's own setup safeguards (backup, AUTO way out, read-back).
2. A **Replay row** on the Fluke panel, for every meter whose profile has Replay (the 199C and the 190 Series II
   two-input), to pick a past screen, capture it into the library like any capture, and go back to live.
3. A capture that is only part of a sweep says so, instead of passing for a whole screen.

## Non-goals

- **ScopeRecord** (30,000 pairs, any command stops it, 31 s per input): its own design, later. It touches polling,
  the recording guard (whose own `IS` would end it) and download timeouts.
- Synchronised A+B: on a running meter the two inputs are downloaded one after the other and come from different
  sweeps. That is true today with 300 pairs as well; it is not changed here (Freeze first gives one sweep).
- Envelope, reference and math traces; a 10,000-sample "Full" mode (the 199C has none); Replay for the 123 or for
  the 192C, 196C, 215C and 225C (not benched).

## Anti-goals (a failure even if it works)

- Changing the meter's setup without the existing backup, AUTO way out and read-back.
- Presenting a partial sweep as a whole screen, or presenting A and B from different sweeps trimmed into what looks
  like one aligned capture.

## Constraints

- 19200 baud optical link (about 1.8 kB/s): 3,000 samples is 3.4 s per input; a `PS` takes about 6.5 s.
- A 199C in AUTO refuses edited setups; MetriDeck's way out is recalling register 15 (`set_settings(...,
  auto_off_register=15)`, already used by the desktop app; the CLI's `fluke set` does not take it). Full AUTO puts
  glitch detect back on.
- On the 199C, `QM` and `QW` end a TrendPlot recording; `RP` is already guarded by the recording check.

## Approaches considered

**How to find out what the 199C does** (decided before this design):
1. Test on the meter first, then build. **Chosen and done** (the bench section above).
2. Build on the 190-202's behaviour and test after. Rejected: the 199C differs (2,400 / 1,200 counts, no Full,
   Replay at screen resolution), and every one of those would have been a wrong guess built into the simulator.
3. All deep modes at once (glitch off, ScopeRecord, Replay, envelopes). Rejected: ScopeRecord is a different
   problem (span, not detail) with its own risks; split out.

**Where Replay lives** (decided by the owner):
1. Driver and command line only, as the 190-2ch has today. Rejected: the analysis happens in the app.
2. **A Replay row on the Fluke panel for both meters. Chosen.**

## The design

### 1. Driver and setup map (199C)

- `setup_map_199c`: decode node 35 as `Acquisition` (`glitch detect` / `normal` / `smooth`, an unknown code shown as
  its bytes, as the other nodes do), and add `Acquisition` to the writable table with the same canonical words as
  the 190-2ch map, so the panel and the CLI treat both maps alike. The 192C, 196C, 215C and 225C share this map and
  so get the setting too, as they already get the other settings.
- `PROFILE_199C.has_replay = True`. The siblings made with `replace(PROFILE_199C, ...)` set `has_replay=False`
  explicitly (not benched).
- `capture()` already keeps `0x82` samples as plain samples and a replayed screen's pairs as an envelope; no change
  there beyond the partial-sweep rule below.

### 2. Partial sweeps

- Where the model's setup map gives the screen time in node 111 (the `199c` and `190-2ch` maps: 12 x s/div), the
  full length of a trace is `screen time / x_resolution`. A trace with fewer steps than that is a **partial sweep**.
  The setup `capture()` already reads in the same hold supplies the screen time. Before the rule covers the
  190-2ch, it is checked against that model's recorded replies (`sim_data/190-2ch`, and the 3,000 / 10,000 /
  30,000-step cases in `docs/hardware-notes.md`): if any whole trace there would read as partial, the rule is
  limited to the `199c` map.
- One input, partial: the capture is kept and its settings say `Fluke partial sweep` = `645 of 2400 samples
  (0.32 s of 1.2 s)`. The panel's status row and the CLI print the same words.
- Two inputs of different lengths: if the meter's display was held for the capture (`status().display_held`, read
  in the same hold), both are cut to the shorter and labelled as above (same sweep, the bench's 645 / 652 case).
  If it was running, the capture is refused as today, with words that say why and what to do: "at this timebase the
  meter sends the sweep it is drawing, and inputs A and B came from different sweeps: capture one input, or Freeze
  the meter and capture again".

### 3. Depth control (desktop app)

- The panel's Depth combo, today shown only for the 190-2ch, is shown for the 199C too. Its items are per model;
  for the 199C: `300 pts (Glitch detect)`, `Up to 3,000 pts (Normal)`, `Up to 3,000 pts (Smooth)`. The tooltip says
  the count depends on the timebase (2,400 at 10 µs/div and slower, 1,200 at 200 ns/div), that slow timebases may
  give part of a sweep, and that AUTO switches glitch detect back on.
- A pick goes through the existing settings write (`_pick("Acquisition", ...)`), so the 199C's AUTO way out, the
  backup and the read-back apply unchanged; the combo follows the meter's value after each Refresh.

### 4. `metrideck fluke samples` (CLI)

- Allowed for the `199c` map as well as `190-2ch`. Same words (`glitch` / `300` / `fast`, `normal`, `smooth`);
  `full` is refused on a 199C ("the 199C has no Full record length"). The description printed is per model.
- In AUTO the 199C refuses as `fluke set` does today, with the same message (no AUTO way out on the command line).

### 5. Replay row (desktop app, 199C and 190-2ch)

```
Replay  [ -3 ▲▼ ]  of 22 screens   [Capture frame]   [Back to live]
```

- Shown when the profile has Replay. The spin box runs from -99 to 0 (0 = newest); "of N screens" comes from
  `replay_status()`, read on Refresh and after each Replay action (one `RP`, about 0.1 s).
- **Capture frame:** one worker job in one hold: `replay(index)`, then the same capture the primary Capture button
  makes (the inputs that are on), saved to the library like any capture. Its settings add `Fluke replay frame` (the
  index) and `Fluke replay screens` (the count). The meter stays in Replay, so the next frame can be captured.
- **Back to live:** `arm()` (`AT`), as the existing Arm action; the panel's HOLD notice follows the meter as it
  does after Arm.
- The row is disabled while Live runs and while a write or capture is busy, as the other capture controls are.
  Closing the panel leaves the meter as it is (in Replay if it was), as Freeze does.
- On the 199C a captured frame is 300 pairs whatever the Depth; the row's tooltip says so. What the 190-2ch sends
  for a replayed frame has not been measured; nothing assumes a count.

### 6. Simulators and recorded replies

- Copy the bench replies the tests need into `tests/fluke/fixtures/199c/` and, byte-identical, `sim_data/199c/`,
  with README lines saying the command and meter state of each: glitch off and smooth at 200 µs/div (A and B), one
  each at 100 ns/div (3,000), 200 ns/div (1,200) and 10 µs/div (2,400), a partial 100 ms/div reply with its setup, the
  held A/B pair (645 / 652), a replayed screen, and the `RP` replies.
- `FakeFluke199CPort`: node 35 `00` / `40` answers `QW 10` / `20` with the recorded `0x82` replies (the simulator's
  setup is 200 µs/div, matching them); `RP` and `RP n` as the 190 fake does (`<count>,<index>`, held), `QW` in
  Replay answers the recorded 300-pair screen, and `AT` leaves Replay.

### 7. Documentation

- `docs/hardware-notes.md`: a new section **199C-7, capture depth and Replay (bench 2026-12-17)** with the facts
  above, including ScopeRecord's (recorded for the later design) and what is not available.
- `docs/guides/fluke-and-openlcr.md`: the 199C's line gains Depth and Replay; the Replay row is described for both
  meters.
- A release-notes line.

## Left to the builder

- Test layout and names, following the existing Fluke tests (codec and setup-map tests on the fixtures, CLI tests on
  the simulator, panel tests with the fake worker), and whether to add a 199C depth case to
  `tests/hardware/test_hw_fluke_set.py` (set Acquisition, check the `QW` count, set it back).
- The exact tolerance of the partial-sweep check (the bench counts were exact: 300, 1,200, 2,400, 3,000).
- Widget details of the Replay row (placement in the options rows, spin box vs combo), within the sketch above.

## Calls made in this design (for the owner to check)

1. Partial sweeps are kept and labelled; two inputs are cut to the same length only when the display was held,
   otherwise refused with an explanation.
2. Capture frame leaves the meter in Replay; Back to live is a separate button.
3. The CLI's `samples` does not leave AUTO on a 199C (matches `fluke set`).
4. Sibling models get the Acquisition setting (shared map) but not Replay.
5. `full` is refused on the 199C rather than mapped to `normal`.
