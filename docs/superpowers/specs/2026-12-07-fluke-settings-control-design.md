# Fluke 123 and 199C settings control: design

- **Date:** 2026-12-07.
- **Status:** approved by the owner on 2026-12-07.
- **Repo:** FreeScope ("Scope Desk Public Snapshot"), branch `feat/fluke-settings` from `main` b69395c.

## Intent

The owner wants the Fluke 123 and the Fluke 199C configured from Scope Desk the way the Hantek is: pick a
V/div, a timebase or a trigger setting in the GUI, and the meter changes. The aim, in the owner's words, is
"full scope features in the gui so they can be integrated into any workflow". Today both meters show their
settings read-only (a decoded table plus **Raw setup…**). The only writes are **Save setup** and
**Load setup** of whole files.

Neither meter has a command for an individual setting. The only way to change one is to:
1. read the meter's whole setup (`QS`);
2. edit the bytes of the node that holds the setting, and recompute that node's checksum;
3. send the whole setup back (`PS`, about 2.5 s with its settle).

This has been proven once, on the 199C: node 111 was edited, and the timebase changed from 1 ms to
200 µs/div with nothing else changed (`docs/hardware-notes.md`, 199C-4). It has never been tried with an
edited setup on the 123. The 123 has loaded unedited saved setups many times (F5a), and its manual warns
that a modified setup can crash the meter.

So the work has two phases:
1. **Record and test every configurable setting on the real meters.**
2. **Build the controls.** They offer only values verified on the real meter.

## Decisions the owner made

- **Recording method: the mix.** The owner does a short front-panel pass for the choices that cannot be
  guessed: trigger modes, coupling, probe settings, measurement kinds and meter modes. They change one
  thing at a time while FreeScope reads the setup after each change. FreeScope fills in the regular series
  itself (each V/div range, each timebase step, positions, trigger level). For each value it writes an
  edited setup, reads it back and takes a screenshot (`QP`), which Claude checks. The 199C comes first,
  because it is connected now.
- **Edited setups may be sent to the 123 as well as the 199C** ("yes"). The condition attached: the
  meter's current setup is saved to a file before each write, so it can always be put back.
- **Approach A: a change applies as soon as a value is picked**, as on the Hantek page.

## Goals

1. **A verified settings map for each model.** For every setting, the map records:
   - the node or nodes that hold it;
   - how a value is encoded and decoded;
   - the list of values verified on the real meter.

   A value counts as verified when it was either:
   - seen in the front-panel pass; or
   - written by FreeScope and confirmed both by the read-back and by the meter's screen.
2. **One "set" operation in the meter driver.** It changes one or more settings in a single write and is
   used by the service, the command line and the GUI alike.
3. **Command line:** `freescope-cli -i <id> fluke set <setting> <value> [<setting> <value> …]`, plus a way
   to list each setting's verified values.
4. **GUI:** on each meter's panel, the read-only Settings table becomes a form like the Hantek page's. It
   has a control for every setting that can be written, and a change applies at once.
5. **A backup before every write.** The meter's setup as it was just before the write is saved to a file
   that **Load setup…** and `fluke setup load` can restore.

## Non-goals

- Settings that the bench shows cannot be changed cleanly by a single edit. A change is clean when the
  meter ends in the same state the front panel would leave it in. For example, switching to ohms mode on
  the 123 rewrites several nodes and turns B off. Such settings stay read-only unless the bench proves a
  clean write.
- Managing the meters' setup memories (`SS`/`RS` registers), clearing memory (`CM`), resetting (`RI`/`DS`)
  or remote keypad. None of this changes.
- Any change to the Hantek page or its command line.
- Fluke 190 Series II: no hardware exists. Its simulator and profile stay read-only.

## Anti-goals (failures even if the controls work)

- **A meter crashed or left in an unknown state with no saved setup to restore.**
- **A 199C TrendPlot recording stopped by a settings change.** Reading the setup stops a recording, so a
  change is refused while one runs, with the same check and wording the 199C's other guarded reads use.
- **A value offered that was never verified on the real meter,** or a "guessed" decode shown as fact.
- **A silent wrong state.** After every write FreeScope reads the setup back. A setting that did not take
  is reported, and the form shows what the meter really holds.
- **A queue of slow writes after quick clicks.** Changes made while a write is running are combined into
  the next one.

## Constraints

- **One optical cable.** The 199C is on COM6 now. The 123 needs the cable moved, so its bench work is a
  separate session with the owner present.
- **Writes are slow** (about 2.5 s for `PS`, plus about 1 s each for the `QS` reads before and after). The
  GUI must show that a write is running.
- **Known `PS` quirks:**
  - On the 123, nodes 17 and 27 come back with their second byte one higher than sent (F5a). Read-back
    checks ignore those two nodes.
  - The 123's closing node 130 (the screen's annotation text) is sent back unchanged. Whether the meter
    redraws its own text after an edit is to be checked on the bench by screenshot.
- **Existing link rules stay:**
  - commands are paced;
  - software flow control is on only for a `PS` block;
  - each exchange that must not be split is one service operation.

  A set (`QS`, edit, `PS`, `QS`) runs under one hold of the meter, so no other program can change the
  meter part-way through. The only exception is an explicit **Override** (see Service below).
- **The 199C recording guard applies to the set operation as it does to `QS`:** `IS` is checked first and
  the change is refused while TrendPlot records. The residual window between the check and the read
  (199C-3) is unchanged.
- **Tests never touch a real port, the service, or the owner's folders.** The simulators must model edited
  setups. Hardware tests sit under `tests/hardware/` as today, and Claude runs them with the owner's
  standing permission.

## Approaches considered

1. **A. Apply on change (chosen).** Each control sends its change when a value is picked. A write takes
   about 3 to 4 s, and changes made meanwhile go into the next write. It works like
   the Hantek page, only slower.
2. **B. Edit, then Apply.** One write for many changes, so it is faster for big changes. It works
   differently from the Hantek page, and an unapplied edit is easy to forget.
3. **C. Recall saved setups only.** This is the simplest, but it gives no control of individual settings,
   which is what the owner asked for.

## Phase 1: recording and testing on the bench

**The bench tool.** `tools/map_fluke_setup.py` grows out of the existing recorders. It has two modes:

- **Watch mode** (the front-panel pass). It reads `QS` every few seconds and saves each block that differs
  from the last, with a short label the operator types (e.g. "trigger slope falling"). It prints which nodes
  changed and how. It never writes to the meter.
- **Write-and-check mode** (the regular series). For each value in a list:
  1. Read `QS` and save it as the backup.
  2. Edit the node, recompute its checksum, and send `PS`.
  3. Read `QS` again and compare: the edited node must hold the value, and every other node must be
     unchanged (apart from the known exceptions).
  4. Take a `QP` screenshot.

  It saves every block and screenshot under `tests/fluke/setup_map/<model>/` and stops at the first
  surprise:
  - a refused `PS`;
  - a node that did not take;
  - another node that changed;
  - a meter that does not answer.

  When it stops, it puts the backup back.

**The 199C session (first).**
- **Already known:** ranges (nodes 14 and 24), timebase (111), trigger source (102) and reading 1
  (node 51).
- **To record in the front-panel pass:**
  - coupling;
  - probe;
  - channel on/off;
  - trigger slope and the trigger modes;
  - reading 2 and the other reading kinds;
  - positions;
  - whether node 113 is the trigger position;
  - what node 115 (the Connect-and-View flags) does when written.
- **Write-and-check:** every V/div range and timebase step the meter offers, the positions, and the
  trigger level once its scale is found.

**The 123 session (second, cable moved).**
- **Already known:** coupling, probe, ranges, positions, timebase, trigger source and slope. All are
  decoded, but only for the values seen on 2026-11-30.
- **The first edited write is the smallest possible:** one timebase step, with the backup saved and a
  screenshot taken. If that does not behave, no further edited writes are sent to the 123, and the 123
  stays read-only. That outcome is reported to the owner.
- **Then:**
  - the front-panel pass for B's probe, the trigger modes and the measurement functions;
  - write-and-check for the series;
  - the trigger level's zero and scale.

**Recording the results.**
- Each session's findings go into `docs/hardware-notes.md` (F5b for the 123, 199C-4 for the 199C), as
  today.
- The blocks are kept as test fixtures.
- The verified values become tables in `setup_map_123.py` and `setup_map_199c.py`. Each table sits beside
  its decoder, with an encoder for each writable setting.

## Phase 2: the build

**Settings model.**
- Each writable setting has a stable name, the same one the decoded settings already use: `A range`,
  `Timebase`, `Trigger source`, and so on.
- Each also has a kind: a choice from a list, or a number from a verified series or range.
- Each has an encoder that turns a value into node bytes, and its list of verified values. The trigger
  level is offered in volts only if the bench finds its scale. Otherwise it stays read-only (raw count).
- Settings the bench could not make writable stay in a read-only list under the form, as today's table.

**Driver.** A set operation on the meter takes a dict of setting → value and runs these steps:
1. Check every name and value against the verified tables, and refuse anything else before sending.
2. On the 199C, check that it is not recording.
3. Read `QS` and save it as the backup.
4. Apply every encoder, recompute the checksum of each edited node, and send `PS`.
5. Read `QS` again and check each edited node.

It returns the decoded settings as read back. If a node did not take, the error names it, and the meter is
left as it is, with the backup path in the message. Writing nothing back on failure is a ruling to confirm
on the bench.

**Service.**
- The set runs in the meter driver under one hold of the meter (`with self.hold():`), as `sync_clock`
  does today, over the existing `QS` exchange and the existing `PS` operation. No new service operation is
  needed. *(My call.)*
- The `PS` block itself is already one service operation, so it is never half-sent.
- An **Override** between the steps behaves as for any other held sequence:
  - Between `QS` and `PS`: nothing has been written; the set fails and says so.
  - Between `PS` and the second `QS`: the meter has the new setup, but it is unverified. The error says
    the read-back did not happen.
- **Ask to release** waits for the set to finish.

**Command line.**
- `freescope-cli -i fluke199c fluke set Timebase 200us "Trigger source" B` (one write for all pairs).
- `freescope-cli -i fluke199c fluke settings --choices` lists each writable setting with its verified
  values.
- Values accept the forms the decoded table shows (`200 µs/div`, `200us`, `2 V/div`, `2V`).
- It uses the service like the other `fluke` commands, with `--direct` as today.

**GUI (each Fluke panel).**
- The Settings table becomes a form **formatted the same way as the Hantek page's setup panel** (owner,
  2026-12-09). Binding, so the two pages read alike:
  - **Boxes:** one `QGroupBox` per input, titled with the input's letter ("A", "B"; the Hantek's "CH1",
    "CH2"), its title in that input's colour and re-coloured on a theme switch, exactly as the Hantek's
    channel boxes. Then one `QGroupBox` "Timebase and trigger". Nothing else is boxed; the read-only
    Readings table and the rest of the panel stay as they are, below the boxes.
  - **Rows:** each box is a `QFormLayout` (label left, control right). An input box's rows, in the
    Hantek's order: an "On" `QCheckBox` as the first, label-less row; "V/div"; "Position"; "Coupling";
    "Probe". The "Timebase and trigger" box's rows: "s/div"; "Trigger position"; "Source"; "Level";
    "Slope"; "Sweep".
  - **Widgets:** V/div and s/div are `StepCombo`s with the units "V" and "s" (typed values snap to the
    verified steps); Coupling, Probe, Source, Slope and Sweep are `NoWheelCombo`s; Position, Trigger
    position and Level are `StepCombo`s over their verified steps. Each is built by the same helpers as the
    Hantek's (`_edit` / `_combo` behaviour: a combo is blank until the meter's value is known; a field sends
    on Enter, on a picked step, or when focus leaves it changed).
  - **Words:** the Hantek's labels and values wherever the meaning is the same: Coupling "DC" / "AC";
    Probe "1", "10", "20", "100", "200", "1000" (as the Hantek's `f"{p:g}"`); Slope "rise" / "fall"; Sweep
    "auto" / "normal" / "single" (the meter's Free run / On trigger / Single shot, said in the tooltip);
    Source "A", "B", "Ext" (the Hantek's "CH1", "CH2"). Level is in volts as on the Hantek (from the
    meter's 1/250-division units and the source's V/div). Position is in divisions (the meter has no volt
    offset), Trigger position in divisions of the present timebase.
  - **Feedback:** after each read-back a field flashes green when the meter took the value and amber when
    it chose another, with the Hantek's colours and times (`_OK_STYLE`, `_DIFF_STYLE`, `FLASH_MS`).
  - **Greyed until the first read**, like the Hantek's settings box.
  - **The 123** gets the same form when Task 8 verifies its settings; until then it keeps the table.
  - The meter's readings are not in the form in v1 (their map is partial).
- **Writing a change.** Picking a value starts a write in the panel's existing worker. The status row says
  "Sending the setup to the meter…". When the write ends, every control shows the read-back value.
- **The form stays usable while a write runs** *(my call)*:
  - Values picked meanwhile are kept as pending changes, merged by setting, so the last pick wins.
  - They are sent as one follow-up write when the current one ends.
  - The panel's other meter actions are busy as they are for any transfer.
- **A failure:**
  - It is shown in the status row.
  - Pending changes are dropped, not sent.
  - The controls show what the meter really holds, so the person sees the failure and the real state
    before deciding again.
- **When the controls are greyed:** while a 199C records (with the existing "Settings paused: TrendPlot is
  recording" wording), while the meter is held by another program, and while a capture or download runs on
  that panel.
- **Probe and V/div** work as on the meter's front panel and on the Hantek page *(my call)*:
  - Changing the probe leaves the range node alone, so the shown V/div scales with the probe factor (the
    bench saw 200 mV × 10:1 shown as 2 V/div).
  - The V/div choices are the verified 1:1 values times the current probe factor; the Hantek page rescales
    its V/div steps the same way.
  - In one set with both the probe and the range, the probe applies first, and the range is read at the
    new probe.
  - `fluke settings --choices` reads the meter's current probe to show the V/div choices.
  - The 199C's probe coupling is checked in its front-panel pass.
- **Refresh** reads the settings as today.
- **Bench lanes stay read-only.**

**Backups.**
- Before every write, the setup just read is saved as `<Library>/setup-backups/<instrument id>/<date
  time>.qs`. This is the format **Save setup…** writes, so **Load setup…** restores it.
- The newest 50 per meter are kept.
- The command line prints the backup path. The GUI status row names it after a failure.

**Tests.**
- Unit tests:
  - encode → decode round-trips on every recorded block;
  - each edited block's checksums are valid;
  - refusals of unverified values.
- Simulator tests: `sim123` and `sim199c` accept an edited `PS`, hold the new node values, and model the
  123's node 17/27 quirk.
- Service tests: the set is one operation, and the recording refusal works.
- Command-line and GUI tests: apply on change, coalescing, greying, and failure display.
- Hardware tests for one write and read-back per setting on each model. Claude runs them at the bench, and
  each restores the meter's setup at the end.

## Settled details (controller's calls)

- The setting names and value texts are the ones the decoded settings already use, so the read-only table,
  the form, the command line and saved captures' settings all agree.
- Writes go through the same 19200-baud session and pacing as other transfers. Nothing new on the link
  layer except calling the existing `PS` path with an edited block.
- The backup folder is in the Library, so the owner can find it next to their captures (my call; an app-data
  folder would hide it).
- The 123's first edited write is a single timebase step. A failure there stops all 123 writes until the
  owner decides.

## Left to the builder

- Control widths (the layout itself is fixed above).
- How coalescing is implemented (e.g. a pending dict merged on completion).
- The bench tool's prompts and file names.
- Help page and README wording, and screenshots via the existing demo script with simulated meters.

## Must not block

- The Meter tab (multimeter readings, manual logging, tagging).
- A later Fluke 190 Series II: its profile gets writable settings only after its own bench session.
