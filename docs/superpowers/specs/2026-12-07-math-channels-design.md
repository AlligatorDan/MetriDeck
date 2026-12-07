# Math channels for every waveform view — design

Date: 2026-12-07. Status: awaiting the owner's approval. Repo: FreeScope ("Scope Desk Public Snapshot"),
branch `feat/math-channels` from `main` 45cc039.

## Intent

The owner wants Scope Desk to carry the full feature set of a real scope's Math menu, "so they can be
integrated into any workflow". Today the only math is the `A − B` / `CH1 − CH2` toggle with Flip in
`WaveformView` (`src/freescope/desk/plot.py`): first two inputs only, same unit only, drawn on screen and in
the cursor readout, never saved, never analysable, never in a report. This work replaces it with general
**math channels** that behave like ordinary channels everywhere a capture goes.

## Decisions the owner made

- **Math results are first-class channels**, not a viewing aid: shown, read by cursors, analysable, saved
  with the capture, in reports.
- **Math setup belongs to the device.** The math chosen on an instrument's page stays the same from capture
  to capture on that device (like a scope's Math menu) until the person changes it. Each device has its own.
- **Approach 3: menus now, formulas later.** Math channels are built from menus (function, inputs,
  parameters). Each definition is stored as a small expression tree that a typed-formula box could produce
  later, so adding formulas later changes no saved file.

## Goals

1. Up to **4 math channels, M1–M4**, on every waveform view: the Hantek page, the Fluke 123 / 190 / 199C
   pages, the Analyse tab and the Bench lanes (all use `WaveformView`).
2. A scope-like function list (below), picked from menus; inputs are real channels **or earlier math
   channels** (M2 = ∫ M1), so most scope math is reachable without typing.
3. Units worked out from the function (V × A → W, ∫ V → V·s, d/dt V → V/s).
4. A math channel appears wherever an input channel appears: Show button, colour, plot curve, axis label,
   cursor readout column, Analyse channel picker (every tool, including Spectrum), saved analyses, Excel
   report (key numbers, charts, CSV) and the full-resolution CSV export.
5. Native names stay: CH1/CH2 on the Hantek, A–D on a 190, A/B on a 123 and 199C, R1–Rn slots untouched.

## Non-goals

- No typed-formula box now (the storage form must allow one later — see "Expression tree").
- No FFT as a math channel in the time plot; FFT stays in Analyse → Spectrum, which can take a math channel.
- No use of any instrument's own math. Math never sends anything to an instrument.
- No math on Log tab readings / meter readings (the planned Meter tab is separate and must not be blocked).
- No new analysis tools.

## Anti-goals (a failure even if it works)

- Any instrument traffic caused by math. A 199C TrendPlot recording stops on any QM/QW; math is pure
  post-processing of samples already in memory or on disk.
- Math results written into the `.npz` as data. The raw samples stay the only stored data; math is always
  recomputed, so a changed definition can never corrupt a capture.
- A math setup on one device leaking onto another device's captures.
- Live mode on the Hantek slowing down noticeably because of math.

## Constraints

- PySide6 / pyqtgraph; `WaveformView` is shared, so build it there once.
- Saved captures are `.npz` + `.json` sidecar (`library.py`); older sidecars have no math and must still
  load; newer sidecars must still load in an older Scope Desk (extra keys are ignored today — keep that).
- Existing `analyses` sidecar entries store `"channel": int`; old entries must keep working.
- Fluke min/max records carry an envelope; math uses the midpoint (`volts`) as `_compute_diff_trace` does
  today, and the result has no envelope band.
- Channels may differ in length, sample rate or trigger index; math resamples onto the first input's time
  grid with NaN outside the common span, as `_compute_diff_trace` does today.
- Tests never touch real hardware, the service or the user's folders (existing test rules).

## Approaches considered

1. **Menu-built math channels** — function, inputs and settings from menus; chaining via earlier math
   channels. Easy, no typos, units derivable; cannot express arbitrary formulas.
2. **Typed formulas** (`intg(A*B)`) read by a small purpose-built parser, never `eval`. Most flexible, but
   harder for quick use, errors only appear while typing, units and tests are much harder.
3. **Menus now, formulas later (chosen).** As 1, but every definition is stored as an expression tree a
   formula parser could also produce. Almost no extra cost now, keeps formulas open.

Dropped: reading the instruments' own math (only the Hantek has it, it differs per model, and querying a
199C risks stopping a recording).

## Functions

| Group | Function | Inputs | Parameters | Result unit |
|---|---|---|---|---|
| Two inputs | add, subtract, multiply, divide | 2 | — | add/sub: needs equal units; mul/div: product/quotient |
| One input | invert (−x) | 1 | — | same |
| | absolute value | 1 | — | same |
| | scale & offset (a·x + b) | 1 | a, b | same (an optional unit override, e.g. a current-probe ratio turning V into A) |
| | integrate (running, from the first sample) | 1 | — | unit·s |
| | derivative | 1 | — | unit/s |
| | low-pass, high-pass filter | 1 | cutoff frequency | same |

Unit names: V·A → W, V/A → Ω, W·s → J, A·s → C, V·V → V², otherwise the plain product/quotient with `·`
and `/`. Divide by zero (or a NaN input) gives NaN at that sample. Add/subtract on inputs with different
units is not offered (the menu disables the pairing, with a tooltip saying why, as today's A − B does).

## Expression tree (stored form)

Each math channel is stored as JSON:

```json
{"id": "M1", "label": "", "expr": {"op": "mul", "args": [{"ch": 1}, {"ch": 2}]}}
{"id": "M2", "label": "", "expr": {"op": "integrate", "args": [{"math": "M1"}]}}
{"id": "M3", "label": "", "expr": {"op": "scale", "args": [{"ch": 3}], "params": {"a": 10, "b": 0, "unit": "A"}}}
```

- Leaves are `{"ch": n}` (an input) or `{"math": "Mk"}` (an earlier math channel, k < this one's index — no
  cycles). A later formula box may produce nested trees; the menus produce depth one plus references.
- `label` is optional; empty means the generated name, e.g. `A × B`, `∫ M1`, `10·C + 0`.
- An unknown `op` (written by a newer Scope Desk) shows that math channel as unavailable with a reason; it
  is never dropped from the file.

## Behaviour

**Device setup.** Each instrument page (Hantek, each Fluke by its instrument id) keeps its math list in
the Desk config (`DeskConfig`, new key `math` → `{instrument id: [definitions]}`), saved like the theme.
Changing math on a page changes it for that device from then on. Every capture saved from that page
(single capture, Capture all, Live save) writes the device's math list into its sidecar (new key `math`).

**Page edits (owner's decision).** Changing math on a device page also rewrites the `math` list in the
sidecar of the capture currently shown on that page, and only that one, so what the person sees is what is
saved. Older captures are never touched by a page edit (they are changed in Analyse). If that capture's save
is still running, the rewrite waits for it; a Live frame that was not saved has no file to rewrite. If the
rewrite fails (file gone, locked, unreadable sidecar), the page says so in its status row and the device
setup still changes.

**Viewing a saved capture** (Analyse, Library preview, Bench lanes showing a saved capture) uses that
capture's own `math` list, never the device's current setup. A capture saved before this feature has no
math; the person can add some in Analyse.

**Editing in Analyse** changes only that one capture's sidecar `math` list (written back with the existing
record lock). It does not change the device setup. Stored analyses on a math channel whose definition
changed are re-run (`analyses.rerun`), so a stored result always matches its definition.

**Bench lanes** show the math curves of the device's setup (for the live view) or of the saved capture, but
have no math controls (they are compact); math is edited on the device's own page.

**Live mode (Hantek)** recomputes math on each frame. If math falls behind, it must skip frames rather than
slow the Live frame rate.

**The old A − B toggle** goes away. Its replacement is one click: `+ Math` offers the two-input subtraction
first, preset to the first two inputs, so the common case stays one click from empty. Flip becomes "swap
inputs" in the math channel's menu.

**Controls under each plot**, replacing today's `Math: [A − B][⇅ Flip]`:

```
Show: [CH1] [CH2]   Math: [M1  CH1 × CH2  W ▾] [M2  ∫ M1  J ▾] [+ Math]
```

Clicking a chip's toggle part shows/hides it; its `▾` opens the menus (function, inputs, parameters,
label, swap inputs, remove). `+ Math` is disabled at four.

**Plot and axes.** Math curves are drawn on the left axis like today's difference trace, in four new
colours distinct from the channel colours, the cursors and each other in both themes (today's diff magenta
can be M1's). A math channel whose unit differs from the left axis's gets its own label colour as today.
The math curves take part in Scope view / Fit signals scaling.

**Analyse, reports, CSV.** Math channels are listed after the inputs in Analyse's channel picker, in report
key numbers and charts, and get their own full-resolution CSV. Analyse entries for math store `"channel":
"M1"` plus the definition they ran on; integer channels are unchanged.

## Settled details (controller's calls, after the builder check)

- **Inputs are the capture's waveform traces**, by the integer channel `Trace.channel` already uses (1–4;
  shown as CH1/CH2, A–D or A/B). A 199C's R1–Rn are readings and TrendPlot recordings go to the Log tab;
  neither is a math input. Analyse entries keep `"channel": int` for inputs.
- **A missing input** (a one-channel capture, a channel switched off, a Live frame without it): the math
  channel stays in the list and in the sidecar, shown as unavailable ("needs CH2") with no curve, no
  readout column, not offered in Analyse or the report. Saving always writes the device's whole list.
- **Bench lanes and any saved capture** use only that capture's own `math` list; a capture without one
  shows no math. The device's current setup never applies to a saved capture except as stated under
  "Page edits" above.
- **Units** come from `Trace.unit` as it is today (no prefix normalisation: the plot's existing SI-prefix
  display handles mV etc.). The scale & offset unit override is free text, trimmed, at most 8 characters,
  empty = keep the input's unit, and uses the existing no-prefix unit rules for display.
- **IDs never renumber.** `+ Math` takes the lowest free of M1–M4. A math channel may only reference a
  lower-numbered one, so a cycle cannot be built. Removing a math channel another one references is
  blocked, with a tooltip naming the user ("M2 uses M1").
- **Report:** a math channel gets the same key-number set as an input (values in its own unit; a number
  that cannot be computed shows "–" as today) and is drawn wherever the report draws input channels, in
  its own colour. **CSV:** one extra full-resolution file per math channel, as each input gets today
  (`write_trace_csv`), on the first input's time grid.
- **Live:** math is computed in the GUI thread on the frame being drawn; if computing it would delay the
  next frame, the frame's math is skipped and the last results stay (latest frame wins). Acceptance: with
  four math channels at Live's record length, the Live frame rate in the existing Live tests is unchanged.
- **Analyse edits** write the capture's sidecar as soon as the person confirms a change in the menu (no
  separate Save), under the existing record lock.

## Left to the builder

- Module layout (a Qt-free `math_channels.py` for evaluation, units and validation is expected, so reports
  and tests use it without Qt).
- Filter design (order, method) and integration/derivative method, documented in the help.
- Exact colours (contrast-checked as the existing ones are), chip and menu layout, menu wording.
- How Spectrum treats a math channel whose unit is not volts (the existing non-volt rule applies).
- Help page and README wording; screenshots via the existing demo script.

## Must not block

- **Meter tab** (multimeter readings, manual logging, tagging): math touches only waveform views.
- **Typed formulas:** the expression tree above is the contract.
