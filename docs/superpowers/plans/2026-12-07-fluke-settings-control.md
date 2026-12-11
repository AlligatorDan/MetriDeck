# Fluke 123 and 199C Settings Control Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for
> tracking.

**Goal:** Record and verify every writable setting of the Fluke 123 and 199C on the bench, then set those
settings from the meter driver, the service, `freescope-cli` and Scope Desk.

**Architecture:**
- The bench work and the build share one data contract. Each model's setup map gets a table of **writable
  settings**, each with an encoder and its **verified values**, beside the existing decoders.
- `FlukeScopeMeter.set_settings` does `QS` → backup → edit nodes → `PS` → `QS` → verify, under one
  `hold()`. The CLI and the Desk panel call it.
- The bench tool records blocks and screenshots. The verified tables are filled from its records.

**Tech Stack:** Python 3.10, click, PySide6, pytest / pytest-qt, the existing Fluke link, codec, simulators
and service.

**Spec:** `docs/superpowers/specs/2026-12-07-fluke-settings-control-design.md`. It is approved and it is
the authority; read it first.

## Global Constraints

**Tests**
- Tests never touch a real serial port, the real Hantek, the service, `%APPDATA%\freescope`,
  `%LOCALAPPDATA%\freescope` or `Documents\FreeScope`.
- Never call `monkeypatch.undo()`.
- Run one pytest process at a time, with `QT_QPA_PLATFORM=offscreen`. The full suite runs in two halves:
  `--ignore=tests/desk`, then `tests/desk`.
- Leave no background processes running.

**Files and commits**
- Files are UTF-8 without BOM, with LF line endings. Never use PowerShell Set-Content or Out-File.
- Commit with `git -c user.name="Patrick Murray" -c user.email=scope-desk@example.invalid commit -F
  <msgfile> -- <paths>`. Run `git add` on new files first.
- Every message ends exactly with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Never stage `docs/beta-release-notes.md`.
- Never push.

**What the meters may be sent**
- Only values verified on the real meter are offered or accepted. An unverified value is refused before
  anything is sent.
- The setup is saved to a backup file before every `PS` that FreeScope makes from an edited setup.
- After every edited `PS`, the setup is read back and each edited node is checked. On the 123, nodes 17
  and 27 are ignored in every "other nodes unchanged" check (the meter rewrites them on each `PS`).
- On the 199C, a set is refused while a TrendPlot records, with `RecordingWouldStop` from the existing
  `_check_not_recording`. Never send it CM, DS, RI, GL, GR, TA, SO, GD or keypad commands.
- On the 123, never send GL, GR, AS, DS, RI or CM in tests on the real meter. Edited `PS` is allowed (owner,
  2026-12-07).
- Hand-runs of the CLI or GUI need FREESCOPE_DESK_CONFIG, FREESCOPE_INSTRUMENTS and FREESCOPE_SERVICE_DIR
  all set to temp paths. The exceptions are the bench tasks and hardware tests, which use the owner's real
  setup with their standing permission.

**Names and behaviour**
- Setting names and value texts are those the decoders already produce (`A range`, `Timebase`,
  `Trigger source`, `2 V/div`, `200 µs/div`, …).
- Backups go to `<captures_dir>/setup-backups/<instrument id>/<YYYYmmdd-HHMMSS>.fluke-setup.json`, the
  newest 50 per meter, in `save_setup`'s file format.
- Probe and range:
  - Changing a probe leaves the range node alone.
  - The range choices are the verified 1:1 values times the current probe factor.
  - In one set, the probe is applied first.

## Review Focus

1. **A meter that misbehaves after `PS`** (no acknowledge, or a refused block). The set fails, names the
   backup file, and does not retry the write. Owner: Task 5 test
   `test_set_failure_names_backup_and_sends_once`.
2. **An edited node that reads back different.** The error names the setting and the node, and the panel
   shows the real values. Owner: Task 5 `test_set_readback_mismatch_reports_setting`, and Task 7
   `test_failed_write_drops_pending_and_shows_meter_state`.
3. **Several quick picks in the GUI.** They make at most two writes in total (the running one and one
   merged follow-up), and the last pick wins. Owner: Task 7 `test_quick_picks_coalesce_into_one_followup`.
4. **A 199C that starts recording between Refresh and a pick.** The set is refused before `QS`, the
   "Settings paused" text shows, and nothing else is sent. Owner: Task 5 `test_set_refused_while_recording`
   and Task 7 `test_pick_while_recording_shows_paused`.
5. **Probe changed in the same set as the range**, or the range picked after a probe change. The meter gets
   the range for the new probe factor. Owner: Task 4 `test_probe_then_range_in_one_set`.

---

### Task 1: Edit a setup block

**Files:**
- Modify: `src/freescope/instruments/fluke/codec.py` (next to `parse_setup`)
- Test: `tests/fluke/test_codec.py`

**Interfaces:**
- Produces:
  - `build_setup(nodes: list[SetupNode]) -> bytes`, the exact inverse of `parse_setup`;
  - `edit_setup(raw: bytes, changes: dict[int, bytes]) -> bytes`, which replaces the data of each node id
    and recomputes its checksum (`sum(data) & 0xff`). It raises `ValueError` naming any id not in the
    block. It keeps node order, headers (0x20 / 0xA0) and the final CR.

- [ ] **Step 1: Write the failing tests**
  - `test_build_setup_round_trips_every_recorded_block`: for every `.bin` under `tests/fluke/setup_map/`
    and every `qs*.bin` fixture under `tests/fluke/fixtures/`, `build_setup(parse_setup(raw)) == raw`.
  - `test_edit_setup_changes_one_node_and_its_checksum`: edit node 111 of a 199C fixture to
    `bytes.fromhex("00000018fc")` (24 x 10^-4, the 199C's 4-byte mantissa and 1-byte exponent). `parse_setup` of the result succeeds, node 111 equals the new
    bytes, and every other node equals the original.
  - `test_edit_setup_refuses_unknown_node`: `pytest.raises(ValueError, match="999")`.
- [ ] **Step 2: Run** `python -m pytest tests/fluke/test_codec.py -q`. Expected: the 3 new tests FAIL.
- [ ] **Step 3: Implement** both functions in `codec.py`.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** "Fluke codec: build and edit a setup block".

### Task 2: Simulators take an edited setup like the meters

**Files:**
- Modify: `src/freescope/instruments/fluke/sim123.py` (the `PS` block receiver, `_receive_block`)
- Modify: `src/freescope/instruments/fluke/sim199c.py` / `sim190.py` (only if the 199C sim does not keep an
  edited `PS` block)
- Test: `tests/fluke/test_f123_setup.py`, `tests/fluke/test_sim199c.py`

**Interfaces:**
- Consumes: Task 1 `edit_setup`.
- Produces: a `sim123` that stores a received block with the second byte of nodes 17 and 27 raised by one
  (F5a; an all-zero node becomes `00 01 00 99 99 b1`, as on the bench). Its checksums are recomputed.
  `sim199c` stores the received block unchanged.

- [ ] **Step 1: Write the failing tests**
  - `test_sim123_ps_bumps_nodes_17_and_27`: `PS` of a block whose node 17 is `00 02 …` reads back
    `00 03 …`, and every other node is identical.
  - `test_sim199c_ps_keeps_edited_block`: an `edit_setup` of node 111 reads back identically through `QS`.
- [ ] **Step 2: Run** both files. Expected: the new tests FAIL (the first certainly; the second if the sim
  ignores `PS`).
- [ ] **Step 3: Implement** the quirk in `sim123`, and `PS` storage in the 199C sim if missing.
- [ ] **Step 4: Run** `python -m pytest tests/fluke -q`. Expected: PASS, with no existing test broken.
- [ ] **Step 5: Commit** "Fluke simulators: take edited setups as the meters do".

### Task 3: Bench tool for mapping and write-and-check

**Files:**
- Create: `tools/map_fluke_setup.py`
- Test: `tests/fluke/test_map_fluke_setup.py` (against the simulators only)

**Interfaces:**
- Consumes: Task 1 `edit_setup` / `parse_setup`; the CLI's meter opener (`cli_fluke._open_instrument`, or
  the same service connection it makes) for `--instrument ID`, and `--port COM6 --direct` as an option.
- Produces: `tools/map_fluke_setup.py watch|write`, plus the importable functions that the tests and the
  controller use:
  - `diff_nodes(before: bytes, after: bytes, ignore: set[int]) -> dict[int, tuple[bytes, bytes]]`.
  - `watch(meter, out: Path, period_s: float = 3.0, label=input) -> None`. It reads `QS` every period and
    saves each changed block as `NN_<label>.bin` with a line in `out/watch.jsonl` (label, time, changed
    nodes as hex). It never sends anything but `QS` and `IS`.
  - `write_and_check(meter, out: Path, node: int, values: list[tuple[str, bytes]], ignore: set[int],
    screenshot: bool = True) -> list[dict]`. For each `(label, data)` it runs these steps:
    1. Read `QS`, and save the backup as a `save_setup`-format file.
    2. `PS` the `edit_setup` block.
    3. Read `QS`, and save the read-back.
    4. Take a `QP` screenshot as a PNG.
    5. Write a line to `out/write.jsonl`.

    It stops at the first surprise: the `PS` is refused or raises, the node does not read back as written,
    or another node changed outside `ignore`. It then `PS`es the backup and returns the lines with the
    surprise recorded.
- Safety:
  - `write` mode needs `--yes-write`.
  - On a 199C, it calls `_check_not_recording` before each step.
  - It refuses a node in a `--forbid` list (default: the 199C's node 130, and node 140).

- [ ] **Step 1: Write the failing tests** (simulators through the in-process fake service, as other Fluke
  service tests do; no real port):
  - `test_diff_nodes_ignores_given_ids`.
  - `test_watch_saves_only_changed_blocks`: the sim's setup is changed between two polls, giving 2 files
    and 1 jsonl line naming the node.
  - `test_write_and_check_records_value_backup_readback_screenshot`.
  - `test_write_and_check_stops_and_restores_on_readback_mismatch`: a sim patched to alter another node →
    the loop stops after the first value, the last `PS` sent equals the backup, and the line says
    `"surprise"`.
  - `test_write_mode_requires_yes_write` (CLI exit code 2).
- [ ] **Step 2: Run** `python -m pytest tests/fluke/test_map_fluke_setup.py -q`. Expected: FAIL (no
  module).
- [ ] **Step 3: Implement** the tool, with argparse as in `tools/record_fluke190.py`.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** "Bench tool: map Fluke setup nodes and check edited writes".

### Task 4: BENCH (controller with the owner): record and verify the 199C

Not dispatched to an implementer. The controller runs it at the bench with the owner (spec, Phase 1). The
199C is on COM6 and is not recording.

- [ ] **Step 1: Front-panel pass.**
  - Run `tools/map_fluke_setup.py watch --instrument fluke199c --out
    tests/fluke/setup_map/199c/watch` and ask the owner to change one thing at a time, typing a label each
    time:
    - A/B coupling;
    - A/B probe (every choice), with what the V/div shows after a probe change;
    - A/B on/off;
    - trigger slope;
    - the trigger modes the menu offers;
    - reading 1 and reading 2 kinds;
    - A/B position (MOVE);
    - Connect-and-View on/off (node 115);
    - trigger position, if the menu has one (node 113).
  - Take a `QP` screenshot at the end. Restore the owner's setup.
- [ ] **Step 2: Write-and-check the series.**
  - V/div steps: every V/div step the meter offers for A and B (node 14 / 24, `0.8 × V/div` at 1:1,
    5-byte number).
  - Timebase steps: every timebase step (node 111, seconds per 12-division screen).
  - The 199C fixtures run from 10 mV/div; reach the extremes from the front panel first if a write of an
    extreme is refused.
  - Positions: ±1, ±2 and ±3 divisions, once the pass identified the node.
  - Trigger level: three levels at two ranges, to find its zero and scale (node 103).
  - Read each screenshot and confirm the screen shows the value.
- [ ] **Step 3: Record.**
  - Write `docs/hardware-notes.md` 199C-4 (or a new 199C-6) with each setting's node, encoding,
    verified values, refusals and surprises.
  - Commit the blocks and the jsonl files under `tests/fluke/setup_map/199c/`. Screenshots stay out of git,
    except one per setting as evidence (`tests/fluke/setup_map/199c/shots/`).
  - Ledger: each setting → writable (clean single edit) or read-only (why).
- [ ] **Step 4: Commit** "199C setup map: front-panel pass and verified writes (bench 2026-12-xx)".

### Task 5: Writable settings model and the driver's set

**Files:**
- Create: `src/freescope/instruments/fluke/writable.py` (model-independent types)
- Modify: `src/freescope/instruments/fluke/setup_map_199c.py` (199C table, from Task 4's notes)
- Modify: `src/freescope/instruments/fluke/setup_map_123.py` (the 123 table, **empty** until Task 8)
- Modify: `src/freescope/instruments/fluke/scopemeter.py` (`SetupMap.writable`, `set_settings`,
  `writable_settings`, the backup helper)
- Test:
  - `tests/fluke/test_writable.py`
  - `tests/fluke/test_setup_map_199c.py`
  - `tests/fluke/test_f123_setup.py`
  - `tests/fluke/test_199c_guard.py`

**Interfaces:**
- Consumes: Task 1 `edit_setup`; Task 4's verified values (in `docs/hardware-notes.md` and the ledger).
- Produces:
  - `writable.py`:
    - `@dataclass(frozen=True) class WritableSetting`, with fields:
      - `name: str`;
      - `kind: Literal["choice", "step"]`;
      - `values: tuple[str, ...]`, the verified texts at a 1:1 probe;
      - `encode: Callable[[str, dict[int, bytes]], dict[int, bytes]]`, which takes the value text and the
        current nodes and returns the node edits;
      - `probe_of: str | None = None`, naming the probe setting that scales this one (`"A probe"` for
        `A range`).
    - `choices(setting, current: dict[str, str]) -> tuple[str, ...]`: the values, rescaled by the current
      probe factor for a probe-scaled setting.
    - `parse_value(setting, text: str, current) -> str`: accepts `200us`, `200 µs/div`, `2V`, `2 V/div`
      and returns the canonical text, or raises `ValueError` listing the choices.
    - `class SetReadbackError(FlukeError)`, carrying `setting`, `node` and `backup: Path`.
  - `SetupMap` gains `writable: Mapping[str, WritableSetting]` (default empty).
  - `_SETUP_MAPS["199c"]` gets the 199C table. `"123"` stays empty until Task 8.
  - `FlukeScopeMeter.writable_settings() -> dict[str, tuple[str, ...]]`: the name → current choices, read
    from one `QS` (the probe factor).
  - `FlukeScopeMeter.set_settings(changes: dict[str, str], backup_dir: Path | None) -> SetResult`, where
    `SetResult(settings: dict[str, str], backup: Path | None)` holds the decoded settings as read back.
    Order of work, inside `with self.hold():`
    1. On the 199C, run `_check_not_recording("PS")`.
    2. Read `QS`.
    3. Parse and validate all changes against `choices` (probes first, then the rest, each at the new
       probe).
    4. Write the backup to `backup_dir` (if given; prune to the newest 50).
    5. `PS` the `edit_setup` block via `self._link.program_setup`.
    6. Read `QS`, and check each edited node; nodes 17/27 are ignored on the 123.

    Any validation error happens before step 4, so nothing is written or sent. A mismatch raises
    `SetReadbackError`. A failed `PS` re-raises with the backup path added to the message. There is no
    retry.
  - `save_setup` and the backup share one serializer: `_setup_file_bytes(block) -> bytes`.

- [ ] **Step 1: Write the failing tests**
  - `test_choices_scale_with_probe`: `A range` at a 10:1 probe lists each verified value ×10.
  - `test_parse_value_accepts_short_forms` (`"200us"` → `"200 µs/div"`).
  - `test_parse_value_refuses_unverified` (the message lists the choices).
  - `test_each_199c_writable_encodes_what_it_decodes`: for every setting and every verified value,
    `decode_settings(edit_setup(raw, encode(v, nodes)))[name] == v`, on a real 199C fixture block.
  - `test_probe_then_range_in_one_set` (Review Focus 5), when the 199C's probe is writable; otherwise test
    it against a 123 table built in the test.
  - `test_set_writes_backup_then_edited_block_and_verifies` (sim199c through the fake service): one backup
    file, one `PS`, and the decoded result shows the new value.
  - `test_set_refuses_unverified_value_and_sends_nothing`: the sim's command log has no `PS`, and no backup
    is written.
  - `test_set_refused_while_recording` (Review Focus 4): the 199C sim recording → `RecordingWouldStop`, with
    no `QS` sent.
  - `test_set_readback_mismatch_reports_setting` (Review Focus 2): a sim that drops the edit →
    `SetReadbackError` naming the setting, the node and the backup.
  - `test_set_failure_names_backup_and_sends_once` (Review Focus 1): `PS` acknowledged 1 → the error names
    the backup, and exactly one `PS` was sent.
  - `test_backups_pruned_to_50`.
  - `test_lost_hold_after_ps_says_unverified`: the hold is overridden between `PS` and the read-back (the
    fake service's override, as in the existing service tests) → the error says the setup was sent but not
    verified, and names the backup.
  - `test_123_has_no_writable_settings_yet`.
- [ ] **Step 2: Run** `python -m pytest tests/fluke -q`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement** `writable.py`, the 199C table (only values Task 4 recorded as verified), and the
  driver methods.
- [ ] **Step 4: Run** `python -m pytest tests/fluke -q`. Expected: PASS.
- [ ] **Step 5: Commit** "Fluke driver: set verified settings with backup and read-back".

### Task 6: Command line `fluke set` and `fluke settings --choices`

**Files:**
- Modify: `src/freescope/cli_fluke.py`
- Test: `tests/fluke/test_cli_199c.py`, `tests/fluke/test_cli_fluke.py`

**Interfaces:**
- Consumes: Task 5 `set_settings`, `writable_settings`, `SetReadbackError`.
- Produces:
  - `freescope-cli [-i ID] fluke set NAME VALUE [NAME VALUE …]`:
    - One set for all pairs. The pairs are checked before the meter is opened: an even count, and names
      that exist in the model's table.
    - The backup dir is `DeskConfig.captures_dir / "setup-backups" / <instrument id>`. The config comes from
      `FREESCOPE_DESK_CONFIG`, as `cli.py` loads it for logs. With `--direct`, the id is
      `<model id>-<port>`.
    - It prints the read-back settings and `backup: <path>`. `--json` emits
      `{"command": "set", "settings": …, "backup": …}`.
  - `freescope-cli fluke settings --choices` lists each writable setting with its current choices. A meter
    with none says "No settings of this meter can be set yet".
  - Exit codes are those of the existing `_exit_codes`.

- [ ] **Step 1: Write the failing tests** (simulators through the in-process service; temp config paths):
  - `test_set_one_value_prints_readback_and_backup`.
  - `test_set_odd_pairs_refused_before_opening` (exit 2, with no service contact).
  - `test_set_unverified_value_lists_choices` (exit 2, nothing sent).
  - `test_settings_choices_lists_writable`.
  - `test_set_json_output`.
  - `test_123_set_says_none_writable`.
- [ ] **Step 2: Run** the two files. Expected: FAIL.
- [ ] **Step 3: Implement**, following the style of the existing `setup` group.
- [ ] **Step 4: Run** `python -m pytest tests/fluke -q`. Expected: PASS.
- [ ] **Step 5: Commit** "freescope-cli fluke set and settings --choices".

### Task 7: Settings form on the Fluke panel

**Files:**
- Modify:
  - `src/freescope/desk/fluke_worker.py` (a `set_settings` action and a `settings_written` signal)
  - `src/freescope/desk/fluke_panel.py` (the form, pending merge and status)
  - `src/freescope/desk/capture_tab.py` (only to call the shared form helpers instead of its own copies;
    the Hantek page's behaviour and look do not change)
- Create: `src/freescope/desk/setup_form.py` (the form helpers both pages use: step field, combo, read-back
  flash, channel-coloured box)
- Test: `tests/desk/test_fluke_panel.py`, `tests/desk/test_fluke_worker.py` (create if absent, following
  `tests/desk/test_capture_tab.py`'s fixtures)

**Interfaces:**
- Consumes: Task 5 `writable_settings`, `set_settings`, `SetResult`, `SetReadbackError`.
- Produces:
  - `FlukeWorker.set_settings(changes: dict[str, str]) -> None`. It runs off the GUI thread like
    `load_setup`, with the backup dir from the panel's config. It emits
    `settings_written = Signal(dict, str)` (the read-back settings and the backup path) or `failed(str)`.
  - `FlukeWorker.writable = Signal(dict)`: name → choices, emitted on Refresh.
  - `FlukePanel.settings_form`: formatted the same way as the Hantek page's setup panel (spec, GUI,
    binding): a `QGroupBox` per input titled "A" / "B" in the input's colour (re-coloured by `apply_theme`),
    then a `QGroupBox` "Timebase and trigger"; each a `QFormLayout`. Rows, in order:
    - input box: "On" checkbox (label-less first row), "V/div", "Position", "Coupling", "Probe";
    - "Timebase and trigger": "s/div", "Trigger position", "Source", "Level", "Slope", "Sweep".

    Widgets and words as the spec lists them (`StepCombo` for V/div, s/div, Position, Trigger position and
    Level; `NoWheelCombo` for the choices; Hantek words: DC/AC, probe "1".."1000", rise/fall,
    auto/normal/single, A/B/Ext; Level in volts). Combos blank until read; the green/amber read-back flash
    with the Hantek's `_OK_STYLE`, `_DIFF_STYLE` and `FLASH_MS`; greyed until the first read. To keep the
    two pages from drifting, move the Hantek's form helpers (the bodies of `_edit`, `_combo`, `_flash` and
    the channel-coloured title) into one shared module (`desk/setup_form.py`) that both pages call; the
    Hantek page's behaviour and look must not change (its tests stay green unchanged). Settings that are not
    writable (and the readings) stay in the existing read-only table below the form.
- Behaviour (spec):
  - **On pick:** if no write is running, start one. Otherwise merge the pick into `_pending` (by name; the
    last wins), and when the running write ends, send `_pending` as one write.
  - **The status row** shows "Sending the setup to the meter…" while a write runs.
  - **On success:** every control shows the read-back.
  - **On failure:** the status shows the error and the backup path, `_pending` is cleared, and every control
    shows a fresh read of the meter.
  - **Greyed** while a 199C records (with the existing `SETTINGS_PAUSED` text), while the meter is held by
    another program, and while a capture or download runs. **Bench lanes:** no form.

- [ ] **Step 1: Write the failing tests** (pytest-qt, a fake worker or the sim through the in-process
  service, temp config):
  - `test_form_shows_one_control_per_writable_setting`.
  - `test_pick_sends_one_set_and_shows_readback`.
  - `test_quick_picks_coalesce_into_one_followup` (Review Focus 3): three picks during a running write give
    exactly one follow-up set, holding the last value of each name.
  - `test_failed_write_drops_pending_and_shows_meter_state` (Review Focus 2).
  - `test_pick_while_recording_shows_paused` (Review Focus 4).
  - `test_range_choices_rescale_after_probe_change`.
  - `test_123_panel_keeps_read_only_table` (no writable settings yet).
  - `test_bench_lane_has_no_form`.
  - `test_form_matches_hantek_layout`: walk both pages' setup boxes and compare structure: the group box
    titles (A/B ↔ CH1/CH2, "Timebase and trigger" in both), `QFormLayout` in each, the row labels in order
    (the Hantek's minus its own-only rows: Offset ↔ Position, Trigger mode, Other trigger modes…, the
    Generator box; the Fluke's own: Trigger position), and the widget class of each row's control.
  - `test_choices_use_hantek_words` and `test_readback_flashes_like_hantek` (green on the value taken,
    amber on a value the meter chose).
- [ ] **Step 1b: Screenshots for the owner.** With the simulated 199C and the simulated Hantek, save the
  two setup panels side by side (the demo script's screenshot helper) to the scratchpad, read them, and fix
  any visible difference in spacing, title colour or widget size before the task review.
- [ ] **Step 2: Run** `QT_QPA_PLATFORM=offscreen python -m pytest tests/desk/test_fluke_panel.py -q`.
  Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `QT_QPA_PLATFORM=offscreen python -m pytest tests/desk -q`. Expected: PASS.
- [ ] **Step 5: Commit** "Scope Desk: set Fluke settings from the panel".

### Task 8: BENCH (controller with the owner): the 123

Not dispatched to an implementer. The owner moves the optical cable to the 123; its port goes in the
instrument list. Then do the following, in this order:

- [ ] **Step 1: The first edited write.** Save the 123's setup with `fluke setup save`. Run one
  `write_and_check` of a single timebase step (node 111, e.g. from the current value to the next 1-2-5
  step), with a screenshot. If it misbehaves (no acknowledge, a lock-up, or the wrong screen), restore it
  with `fluke setup load`. Stop all 123 writes, record the result, and tell the owner: the 123 stays
  read-only.
- [ ] **Step 2: Front-panel pass** (watch mode): B probe, the trigger modes, measurement functions, and any
  value of a known node not yet seen. Coupling, probe, range, position, timebase and slope are already
  mapped (F5b).
- [ ] **Step 3: Write-and-check the series:**
  - every V/div step at 1:1 for A and B (node 14/24, mantissa 0x04/0x08/0x10 × 10^n);
  - every timebase step (node 111);
  - positions ±1, ±2, ±3 (node 13/23, 252 counts per division);
  - trigger level at three levels and two ranges (node 103);
  - coupling, on/off and probe choices (nodes 10/20, 11/21).

  Check each screenshot.
- [ ] **Step 4: Record** in `docs/hardware-notes.md` F5b and the ledger. Then dispatch an implementer to
  fill `setup_map_123.py`'s writable table with exactly the verified values, using Task 5's tests pattern:
  - `test_each_123_writable_encodes_what_it_decodes`;
  - `test_123_has_no_writable_settings_yet` becomes `test_123_writable_names`.

  Run `python -m pytest tests/fluke -q`.
- [ ] **Step 5: Commit** "123 setup map: verified writes (bench 2026-12-xx)" (blocks, notes, table).

### Task 9: Hardware tests, help and docs

**Files:**
- Create: `tests/hardware/test_hw_fluke_set.py`
- Modify:
  - `src/freescope/desk/help.html` (the Fluke panel entry)
  - `README.md` (the Fluke section)
  - `docs/hardware-notes.md` (F6 / 199C-5: what is now verified)
  - `tools/desk_screenshots.py`, if the Fluke shot should show the form
- Test: `tests/desk/test_help_text.py`

**Interfaces:**
- Consumes: Tasks 5–8.
- Produces: `test_hw_fluke_set_each_writable(instrument)`, parametrised over the models in the owner's
  instrument list with a non-empty table. For each writable setting it:
  1. reads the current value;
  2. sets another verified value;
  3. checks the read-back;
  4. sets the original back.

  At the end it loads the backup taken at the start, so the meter is left as found. It is marked as the
  existing hardware tests are (skipped unless the hardware option is given). Claude runs it at the bench.

- [ ] **Step 1: Write the failing test** `test_help_describes_fluke_settings_form` in
  `tests/desk/test_help_text.py`. The help mentions setting a Fluke's settings from its panel, "backup",
  and that only values checked on the real meter are offered.
- [ ] **Step 2: Run it.** Expected: FAIL.
- [ ] **Step 3: Write** the help sentence, the README section (with a `fluke set` example and the backup
  folder), the hardware test, and the hardware-notes updates. Re-shoot screenshots with temp config, service
  and instrument paths, if the script changes.
- [ ] **Step 4: Run** the full suite in two halves. Both must PASS; record the counts. Then the controller
  runs `test_hw_fluke_set.py` on each connected meter and records the result in hardware-notes.
- [ ] **Step 5: Commit** "Fluke settings: help, README, hardware test".
