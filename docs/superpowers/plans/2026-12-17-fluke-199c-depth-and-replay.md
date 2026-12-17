# Fluke 199C Capture Depth and Replay Row Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a Fluke 199C capture up to 3,000 16-bit samples per input (Depth control and `fluke samples`), label partial sweeps honestly, and add a Replay row to the Fluke panel for the 199C and the 190 Series II (two inputs).

**Architecture:** The 199C's acquisition mode is setup node 35, written through the existing `set_settings` path (backup, AUTO way out, read-back). `capture()` learns the screen time from node 111 and labels or trims partial sweeps. Replay reuses the driver's `replay()` / `replay_status()`, enabled for the 199C by its profile, and gets a worker job and a panel row. The simulator answers from replies recorded on the bench on 2026-12-17.

**Tech Stack:** Python 3.10, PySide6 + pytest-qt (desk), click (CLI), numpy, pytest.

**Spec:** `docs/superpowers/specs/2026-12-17-fluke-199c-depth-and-replay-design.md` (approved 2026-12-17). Bench evidence: `.superpowers/sdd/2026-12-17-fluke-199c-depth/` (`findings.md`, `bench/`; gitignored, local only).

## Global Constraints

- Work on a branch, `feat/fluke-199c-depth-replay`, off `main`. Stage files by name: the working tree holds the owner's uncommitted `docs/beta-release-notes.md`, `captures/` and `freescope-artifacts/`, which no commit here touches.
- Recorded replies are byte-for-byte what the meter sent; every `.bin` in `tests/fluke/fixtures/199c/` has an identical copy in `src/metrideck/instruments/fluke/sim_data/199c/` (`test_fixtures_and_simulator_copies_are_identical` enforces it) and a row in that folder's `README.md`.
- Acquisition words are the 190-2ch map's: `glitch detect` (node 35 `80`), `normal` (`00`), `smooth` (`40`).
- Depth items on a 199C, verbatim: `300 pts (Glitch detect)`, `Up to 3,000 pts (Normal)`, `Up to 3,000 pts (Smooth)`.
- Partial-sweep label, verbatim shape: `813 of 2400 samples (406.5 ms of 1.2 s)` - steps, expected steps, then both durations through `units._eng(..., _TIME_UNITS)`.
- Refusal for two running inputs of different lengths, verbatim: `at this timebase the meter sends the sweep it is drawing, and inputs A and B came from different sweeps: capture one input, or Freeze the meter and capture again`.
- Capture settings keys added: `Fluke partial sweep`, `Fluke replay frame`, `Fluke replay screens`.
- The CLI never leaves a 199C's AUTO (as `fluke set`); only the desktop app's writes do, through `auto_off_register=15`.
- Replay only where the profile says `has_replay`: the 199C and the 190-2ch. The 192C, 196C, 215C and 225C state `has_replay=False`.
- No code sends CM, DS, RI, GL, GR, SO, GD or a keypad command to a meter.

## Review Focus

1. A meter put back in AUTO after a Depth pick (AUTO sets node 35 to `80`): after Refresh the Depth combo shows `300 pts (Glitch detect)`, not the stale pick. Test in Task 7.
2. Capture frame while a 199C's TrendPlot is recording: refused with the recording words, nothing sent that would end the recording (no `RP`, no `QW`). Test in Task 6.
3. Capture frame with input B off: only A is captured, as the primary Capture does. Test in Task 6.
4. Whole traces never read as partial: every recorded full trace (300 pairs, 1,200, 2,400, 3,000 samples) gives no `Fluke partial sweep`. Test in Task 4.
5. A frame older than the buffer holds: once Refresh has read `22,0`, the spin box goes no lower than -21 (0 is the newest of the 22), so Capture frame never asks for a screen that is not there; before any read it allows -99. Test in Task 7; the meter's own answer at the edge is checked on the bench in Task 8.

---

### Task 1: Recorded replies, fixtures and the bench write-up

**Files:**
- Create (each in `tests/fluke/fixtures/199c/` and, identical, `src/metrideck/instruments/fluke/sim_data/199c/`), copied from `.superpowers/sdd/2026-12-17-fluke-199c-depth/bench/`:

  | new name | from | what it is |
  |---|---|---|
  | `qs_normal_200us.bin` | `03-glitchoff-200us_readback_qs.bin` | 200 µs/div, node 35 `00`, AUTO off |
  | `qw10_normal_200us.bin` / `qw20_normal_200us.bin` | `03-glitchoff-200us_qw10.bin` / `_qw20.bin` | 2,400 samples, `0x82` |
  | `qw10_smooth_200us.bin` | `04-smooth-200us_qw10.bin` | 2,400 samples, node 35 `40` |
  | `qw10_normal_100ns.bin` | `06-sweep-100ns_qw10.bin` | 3,000 samples, 0.4 ns |
  | `qw10_normal_200ns.bin` | `07-sweep-200ns_qw10.bin` | 1,200 samples, 2 ns |
  | `qw10_normal_10us.bin` | `06-sweep-10us_qw10.bin` | 2,400 samples, 50 ns |
  | `qs_normal_100ms.bin` | `08-roll-100ms_readback_qs.bin` | 100 ms/div, free run, node 35 `00` |
  | `qw10_partial_100ms.bin` | `08-roll-100ms_qw10.bin` | 813 of 2,400 samples |
  | `qs_ontrigger_100ms.bin` | `09-single-100ms_readback_qs.bin` | 100 ms/div, on trigger (single shot read back as on trigger) |
  | `qw10_held_100ms.bin` / `qw20_held_100ms.bin` | `11-hold-100ms_qw10.bin` / `_qw20.bin` | held with `HO`: 645 / 652 samples |
  | `qw10_replay_100ms.bin` | `10-replay-100ms-rp-1_qw10.bin` | `RP -1`, 300 pairs `0x41`, 4 ms apart |
- Modify: `tests/fluke/fixtures/199c/README.md` (one row per file above, the 2026-12-17 bench line: A ~60 Hz sine, B 0-5 V 1 kHz square, A and B 2 V/div at 10:1)
- Modify: `docs/hardware-notes.md` (new section `## 199C-7. Capture depth and Replay (bench 2026-12-17)` after 199C-6, from `findings.md` sections 1-4, ScopeRecord included as recorded fact)
- Test: `tests/fluke/test_199c_depth_fixtures.py`

**Interfaces:**
- Produces: the fixture names above, used by Tasks 3, 4 and 7.

- [ ] **Step 1: Write the failing test**

```python
@pytest.mark.parametrize("name, minmax, steps, x_res", [
    ("qw10_normal_200us.bin", False, 2400, 1e-6),
    ("qw20_normal_200us.bin", False, 2400, 1e-6),
    ("qw10_smooth_200us.bin", False, 2400, 1e-6),
    ("qw10_normal_100ns.bin", False, 3000, 4e-10),
    ("qw10_normal_200ns.bin", False, 1200, 2e-9),
    ("qw10_normal_10us.bin", False, 2400, 5e-8),
    ("qw10_partial_100ms.bin", False, 813, 5e-4),
    ("qw10_held_100ms.bin", False, 645, 5e-4),
    ("qw20_held_100ms.bin", False, 652, 5e-4),
    ("qw10_replay_100ms.bin", True, 300, 4e-3),
])
def test_recorded_depth_replies_decode_to_what_the_bench_saw(name, minmax, steps, x_res):
    admin_raw, sample_raw = split_waveform(fixture(name), framing="190", parts=("administration", "sample"))
    admin, block = decode_admin(admin_raw, framing="190"), decode_samples(sample_raw, framing="190")
    assert block.minmax is minmax and block.signed is (not minmax)
    assert block.values.size // (2 if minmax else 1) == steps
    assert admin.x_resolution == pytest.approx(x_res)

def test_recorded_depth_setups_hold_the_bench_nodes():
    assert nodes(fixture("qs_normal_200us.bin"))[35] == b"\x00"
    assert nodes(fixture("qs_normal_100ms.bin"))[111] == bytes.fromhex("0000000cff")    # 1.2 s screen
    assert nodes(fixture("qs_ontrigger_100ms.bin"))[105] == b"\x01\x00"
```

- [ ] **Step 2: Run it to see it fail**

Run: `python -m pytest tests/fluke/test_199c_depth_fixtures.py -q`
Expected: FAIL, `FileNotFoundError` on the first fixture.

- [ ] **Step 3: Copy the files, write the README rows and the 199C-7 section**

- [ ] **Step 4: Run the new test and the copies check**

Run: `python -m pytest tests/fluke/test_199c_depth_fixtures.py tests/fluke/test_sim199c.py::test_fixtures_and_simulator_copies_are_identical -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add tests/fluke/fixtures/199c src/metrideck/instruments/fluke/sim_data/199c tests/fluke/test_199c_depth_fixtures.py docs/hardware-notes.md
git commit -m "test(fluke199c): record the 2026-12-17 depth and replay bench replies"
```

---

### Task 2: The 199C's Acquisition setting and Replay in its profile

**Files:**
- Modify: `src/metrideck/instruments/fluke/setup_map_199c.py` (node 35 constants, `decode_settings`, `WRITABLE_199C`)
- Modify: `src/metrideck/instruments/fluke/profiles.py` (`PROFILE_199C`, `PROFILE_192C`, `PROFILE_196C`, `PROFILE_215C`, `PROFILE_225C`)
- Test: `tests/fluke/test_setup_map_199c.py`, `tests/fluke/test_profile_199c.py`

**Interfaces:**
- Produces: `ACQUISITION_199C: dict[int, str] = {0x80: "glitch detect", 0x00: "normal", 0x40: "smooth"}`; `decode_settings(raw)["Acquisition"]`; `WRITABLE_199C["Acquisition"]`, a `WritableSetting("Acquisition", "choice", ("glitch detect", "normal", "smooth"), ...)` placed right after `"Timebase"`, encoding to `{35: bytes([code])}`; `PROFILE_199C.has_replay is True`.

- [ ] **Step 1: Write the failing tests**

```python
def test_node_35_decodes_as_the_acquisition_mode():
    assert decode_settings(_fixture("qs_scope_200us.bin"))["Acquisition"] == "glitch detect"
    assert decode_settings(_fixture("qs_normal_200us.bin"))["Acquisition"] == "normal"
    assert decode_settings(edit_setup(_fixture("qs_scope_200us.bin"), {35: b"\x01"}))["Acquisition"] == "unknown (0x01)"

def test_acquisition_is_writable_with_the_190_words():
    setting = WRITABLE_199C["Acquisition"]
    assert (setting.kind, setting.values) == ("choice", ("glitch detect", "normal", "smooth"))
    assert setting.encode("smooth", {}) == {35: b"\x40"}
    assert list(WRITABLE_199C).index("Acquisition") == list(WRITABLE_199C).index("Timebase") + 1

def test_replay_is_the_199c_s_alone_among_its_siblings():          # test_profile_199c.py
    assert profiles.PROFILE_199C.has_replay is True
    for sibling in (profiles.PROFILE_192C, profiles.PROFILE_196C, profiles.PROFILE_215C, profiles.PROFILE_225C):
        assert sibling.has_replay is False
```

Add `"Acquisition": "glitch detect"` to the expected dict of `test_a_200us_scope_setup_decodes_to_what_the_meter_showed` and of any other test that compares a whole 199C `decode_settings` result.

- [ ] **Step 2: Run them to see them fail**

Run: `python -m pytest tests/fluke/test_setup_map_199c.py tests/fluke/test_profile_199c.py -q`
Expected: FAIL (`KeyError: 'Acquisition'`, `has_replay is False`).

- [ ] **Step 3: Implement**

Decode node 35 as `setup_map_190` does (one byte, `_unknown(data)` otherwise). In `profiles.py` set `has_replay=True` on `PROFILE_199C` with a comment citing `hardware-notes.md` 199C-7, and `has_replay=False` explicitly in each sibling's `replace(...)`.

- [ ] **Step 4: Run the Fluke suite**

Run: `python -m pytest tests/fluke -q`
Expected: PASS. `tests/fluke/test_hw_fluke_set_logic.py` now also drives an `Acquisition` case against the simulator; it must pass unchanged.

- [ ] **Step 5: Commit**

```bash
git add src/metrideck/instruments/fluke/setup_map_199c.py src/metrideck/instruments/fluke/profiles.py tests/fluke/test_setup_map_199c.py tests/fluke/test_profile_199c.py
git commit -m "feat(fluke199c): acquisition mode setting (node 35) and replay in the profile"
```

---

### Task 3: The simulated 199C answers glitch-off traces and Replay

**Files:**
- Modify: `src/metrideck/instruments/fluke/sim199c.py`
- Test: `tests/fluke/test_sim199c.py`

**Interfaces:**
- Consumes: Task 1's fixtures.
- Produces: `FakeFluke199CPort(..., traces: dict[int, bytes] | None = None, replay_count: int = 22)`; attributes `port.traces`, `port.replay_count`, `port.replay_index` (0 = live), the existing `port.setup` and `port.in_hold`. `fake_link(**port_kwargs)` passes them through.

Rules, in scope mode:
- `traces` set: `QW 10` / `QW 20` answer from it (the B-off refusal still applies first).
- Otherwise node 35 `00`: `qw10_normal_200us.bin` / `qw20_normal_200us.bin`; `40`: `qw10_smooth_200us.bin` / `qw20_normal_200us.bin` (no smooth B was recorded); else as today.
- `RP`: `f"{replay_count},{replay_index}\r"`. `RP n`: n outside -99..0 is acknowledge 1 (`_OUT_OF_RANGE`); otherwise sets `replay_index = n` and `in_hold = True`. This is `sim190`'s rule; no mode rule is added, because the bench never sent `RP` outside scope mode.
- While `replay_index != 0`: `QW 10` / `QW 20` answer `qw10_scope.bin` / `qw20_scope.bin` (a past screen is 300 pairs whatever node 35 says).
- `AT`: also sets `replay_index = 0`.

- [ ] **Step 1: Write the failing tests**

```python
def test_glitch_off_answers_the_recorded_16_bit_traces():          # node 35 00, then 40
    # port.setup = edit_setup(port.setup, {35: b"\x00"}): QW 10 == fixture("qw10_normal_200us.bin"), QW 20 == ..._qw20
    # node 35 40: QW 10 == fixture("qw10_smooth_200us.bin")

def test_given_traces_answer_qw_10_and_20():
    # FakeFluke199CPort(traces={10: fixture("qw10_partial_100ms.bin")}): QW 10 == that fixture

def test_rp_reports_screens_and_index_and_rp_n_holds_until_at():
    # RP -> "22,0"; RP -3 -> ack 0; IS has bit 256; RP -> "22,-3"
    # with node 35 00: QW 10 == fixture("qw10_scope.bin")
    # AT -> RP "22,0" and IS without bit 256

@pytest.mark.parametrize("command", ["RP 1", "RP -100"])
def test_rp_outside_0_to_minus_99_is_acknowledge_1(command): ...
```

Drive the port with the helpers this module's other tests already use; the bodies hold exactly the assertions in the comments.

- [ ] **Step 2: Run them to see them fail**

Run: `python -m pytest tests/fluke/test_sim199c.py -q`
Expected: the four new tests FAIL; the existing ones PASS.

- [ ] **Step 3: Implement the rules above in `FakeFluke199CPort`**

- [ ] **Step 4: Run the Fluke suite**

Run: `python -m pytest tests/fluke -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/metrideck/instruments/fluke/sim199c.py tests/fluke/test_sim199c.py
git commit -m "test(sim199c): glitch-off traces, given traces and the replay buffer"
```

---

### Task 4: Partial sweeps in `capture()`

**Files:**
- Modify: `src/metrideck/instruments/fluke/scopemeter.py` (`SetupMap`, `_SETUP_MAPS`, `capture()`, a module helper)
- Modify: `src/metrideck/instruments/fluke/setup_map_199c.py` (`screen_seconds_199c`)
- Modify, conditionally: `src/metrideck/instruments/fluke/setup_map_190.py` (`screen_seconds_190`)
- Test: `tests/fluke/test_199c_depth.py`

**Interfaces:**
- Consumes: Task 3's `traces`, `setup`, `in_hold`, `replay_index` on the simulated port; Task 1's fixtures.
- Produces:
  - `SetupMap.screen_seconds: Callable[[bytes], float | None] | None = None` (a new last field).
  - `screen_seconds_199c(raw: bytes) -> float | None`: node 111 as seconds per screen (12 x s/div), None if missing or unreadable.
  - `DIFFERENT_SWEEPS: str` in `scopemeter`, the refusal text from Global Constraints.
  - Capture settings key `Fluke partial sweep`.

Rule, applied after the hold, before the existing "different timebases" check, only when the model's map has `screen_seconds` and it reads a value:
- `expected = round(screen_s * trace.srate)` per trace.
- Lengths differ, `srate` and `trigger_index` are the same, and the shortest is below `expected`: if the display was held (`status().display_held`, from the one `status()` the capture already reads, which also gives `triggered`), cut every trace to the shortest (`dataclasses.replace`, envelope sliced too); otherwise raise `ProtocolError(DIFFERENT_SWEEPS)`.
- After that, a trace below `expected` adds `settings["Fluke partial sweep"]`, shaped as in Global Constraints.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_glitch_off_capture_is_2400_plain_samples_per_input(meter, port):
    port.setup = edit_setup(port.setup, {35: b"\x00"})
    capture, settings = meter.capture("AB")
    assert [len(capture.traces[ch].volts) for ch in (1, 2)] == [2400, 2400]
    assert capture.traces[1].envelope is None and settings["Acquisition"] == "normal"
    assert "Fluke partial sweep" not in settings

def test_a_partial_sweep_of_one_input_is_kept_and_labelled(meter, port):
    port.setup, port.traces = fixture("qs_normal_100ms.bin"), {10: fixture("qw10_partial_100ms.bin")}
    capture, settings = meter.capture("A")
    assert len(capture.traces[1].volts) == 813
    assert settings["Fluke partial sweep"] == "813 of 2400 samples (406.5 ms of 1.2 s)"

def test_held_inputs_of_different_lengths_are_cut_to_the_shorter(meter, port):
    port.setup = fixture("qs_ontrigger_100ms.bin")
    port.traces = {10: fixture("qw10_held_100ms.bin"), 20: fixture("qw20_held_100ms.bin")}
    port.in_hold = True
    capture, settings = meter.capture("AB")
    assert [len(capture.traces[ch].volts) for ch in (1, 2)] == [645, 645]
    assert settings["Fluke partial sweep"] == "645 of 2400 samples (322.5 ms of 1.2 s)"

def test_running_inputs_of_different_lengths_are_refused_with_the_reason(meter, port):
    port.setup = fixture("qs_ontrigger_100ms.bin")
    port.traces = {10: fixture("qw10_held_100ms.bin"), 20: fixture("qw20_held_100ms.bin")}
    with pytest.raises(ProtocolError, match="came from different sweeps"):
        meter.capture("AB")

@pytest.mark.parametrize("setup, trace", [                       # Review Focus 4
    ("qs_scope_200us.bin", "qw10_scope.bin"),                    # 300 pairs
    ("qs_normal_200us.bin", "qw10_normal_200us.bin"),            # 2,400
])
def test_a_whole_trace_is_never_labelled_partial(meter, port, setup, trace):
    port.setup, port.traces = fixture(setup), {10: fixture(trace)}
    assert "Fluke partial sweep" not in meter.capture("A")[1]

@pytest.mark.parametrize("timebase, trace", [                    # Review Focus 4: the other recorded counts
    ("100 ns/div", "qw10_normal_100ns.bin"), ("200 ns/div", "qw10_normal_200ns.bin"), ("10 µs/div", "qw10_normal_10us.bin")])
def test_whole_traces_at_other_timebases_are_not_partial(meter, port, timebase, trace):
    # port.setup = fixture("qs_normal_200us.bin") with node 111 set by WRITABLE_199C["Timebase"].encode(timebase, nodes)
    # port.traces = {10: fixture(trace)}; assert "Fluke partial sweep" not in meter.capture("A")[1]

def test_a_replayed_screen_is_a_whole_300_pair_trace(meter, port):
    port.setup = edit_setup(port.setup, {35: b"\x00"})
    meter.replay(-1)
    capture, settings = meter.capture("A")
    assert len(capture.traces[1].volts) == 300 and capture.traces[1].envelope is not None
    assert "Fluke partial sweep" not in settings

def test_the_recorded_190_2ch_scope_trace_is_a_whole_sweep():
    # screen_seconds_190(sim_data/190-2ch/qs_scope.bin) / x_resolution of sim_data/190-2ch/qw10_scope.bin
    # rounds to that trace's step count
```

Fixtures `meter` / `port`: `link = sim199c.fake_link(); port = link._port; meter = FlukeScopeMeter(link)`, with the link pauses switched off as `tests/fluke/test_199c_meter.py`'s `no_pacing` does.

- [ ] **Step 2: Run them to see them fail**

Run: `python -m pytest tests/fluke/test_199c_depth.py -q`
Expected: the partial-sweep and held-cut tests FAIL (no label; the held pair raises "different timebases"); the others may already pass.

- [ ] **Step 3: Implement `screen_seconds_199c`, the `SetupMap` field and the rule; register it for `"199c"`**

- [ ] **Step 4: Decide the 190-2ch**

Implement `screen_seconds_190` and register it for `"190-2ch"` only if `test_the_recorded_190_2ch_scope_trace_is_a_whole_sweep` passes and `python -m pytest tests/fluke tests/desk -q` shows no new failure with it registered. Otherwise leave `"190-2ch"` without it, mark that test `xfail` with the reason it gave, and say so in the commit message.

- [ ] **Step 5: Run the suites**

Run: `python -m pytest tests/fluke tests/desk -q`
Expected: PASS

- [ ] **Step 6: Commit**

```bash
git add src/metrideck/instruments/fluke/scopemeter.py src/metrideck/instruments/fluke/setup_map_199c.py src/metrideck/instruments/fluke/setup_map_190.py tests/fluke/test_199c_depth.py
git commit -m "feat(fluke): label partial sweeps and cut held inputs to one sweep"
```

---

### Task 5: `metrideck fluke samples` on a 199C

**Files:**
- Modify: `src/metrideck/cli_fluke.py` (`samples`)
- Modify: `docs/guides/fluke-and-openlcr.md` (the 199C line in the model list and the command examples: `metrideck -i fluke199c fluke samples normal`, `metrideck -i fluke199c fluke replay -f -3`)
- Test: `tests/fluke/test_cli_199c.py`

**Interfaces:**
- Consumes: Task 2's `Acquisition` setting.
- Produces: `samples` accepts `setup_map in ("190-2ch", "199c")`. On a 199C it prints `Acquisition = glitch detect (300 min/max pairs per input)` or `Acquisition = normal (up to 3,000 16-bit samples per input, depending on the timebase)` (likewise `smooth`), and refuses `full` with a usage error containing `the 199C has no Full record length`. The 190-2ch output is unchanged.

- [ ] **Step 1: Write the failing tests**

```python
def test_samples_on_a_199c_says_glitch_detect(fake_199c):
    result = run_cli("-i", "fluke199c", "fluke", "samples")
    assert result.exit_code == 0
    assert "Acquisition = glitch detect (300 min/max pairs per input)" in result.output

def test_samples_normal_on_a_199c_with_auto_off_writes_node_35(fake_199c):
    # the simulated meter's setup edited to AUTO off (node 115 = 00) before the command
    result = run_cli("-i", "fluke199c", "fluke", "samples", "normal")
    assert result.exit_code == 0 and "Acquisition = normal" in result.output
    # the served port's setup has node 35 == b"\x00"

def test_samples_on_a_199c_in_auto_is_refused_and_nothing_is_sent(fake_199c):
    result = run_cli("-i", "fluke199c", "fluke", "samples", "normal")
    assert result.exit_code != 0 and "AUTO" in result.output
    # no PS reached the served port; node 35 still b"\x80"

def test_samples_full_is_refused_on_a_199c(fake_199c):
    result = run_cli("-i", "fluke199c", "fluke", "samples", "full")
    assert result.exit_code == 2 and "the 199C has no Full record length" in result.output
```

- [ ] **Step 2: Run them to see them fail**

Run: `python -m pytest tests/fluke/test_cli_199c.py -q -k samples`
Expected: FAIL with `samples is not available on Fluke 199C`.

- [ ] **Step 3: Implement, and update the guide**

- [ ] **Step 4: Run the CLI tests**

Run: `python -m pytest tests/fluke/test_cli_199c.py tests/fluke/test_cli_fluke.py -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/metrideck/cli_fluke.py tests/fluke/test_cli_199c.py docs/guides/fluke-and-openlcr.md
git commit -m "feat(cli): fluke samples on the 199C"
```

---

### Task 6: Worker: the replay buffer and Capture frame

**Files:**
- Modify: `src/metrideck/desk/fluke_worker.py`
- Test: `tests/desk/test_fluke_199c.py`, `tests/desk/test_fluke190_panel.py` (one 190-2ch case)

**Interfaces:**
- Consumes: `FlukeScopeMeter.replay(index)`, `replay_status() -> (screens, index)`, `capture(channels)`; Task 3's simulator.
- Produces:
  - `replay_state = Signal(int, int)`: screens, index.
  - `refresh()` emits `replay_state` when `meter.profile.has_replay`, after the readings. A `RecordingWouldStop` there is swallowed: nothing is emitted and nothing else changes. `run_action("arm")` on such a meter reads and emits it too, inside the same job, after `AT`.
  - `@Slot(int, object) capture_replay(self, index: int, tag: object = None) -> None`: one `_run(..., name="capture")` job, one `meter.hold()`: `replay(index)`, `replay_status()`, the inputs that are on (the same choice `capture("auto")` makes; move that branch into `_auto_inputs(self, meter) -> str`, returning `""` when none is on), `capture(inputs)`. It adds `settings["Fluke replay frame"] = str(index_read_back)` and `settings["Fluke replay screens"] = str(screens)`, emits `captured(capture, settings, tag)`, `replay_state(screens, index_read_back)` and the held state (`_note_held`). No input on: `capture_skipped(tag, "inputs A and B are off on the meter")`. Failures take `capture()`'s except chain: `ScopeBusy` → `capture_skipped(tag, _explain(e))`; `Cancelled` re-raised; anything else (a `RecordingWouldStop` from the driver's recording guard included, since it is a `ProtocolError`) → `capture_failed(tag, _explain(e))`, then re-raised.

- [ ] **Step 1: Write the failing tests**

```python
def test_refresh_reports_the_replay_buffer(qtbot, rig):
    panel, port, worker = rig("scope")
    with qtbot.waitSignal(worker.replay_state, timeout=20000) as got:
        panel.refresh_button.click()
    assert got.args == [22, 0]

def test_capture_replay_selects_the_frame_and_keeps_its_index(qtbot, rig):
    panel, port, worker = rig("scope")
    with qtbot.waitSignal(worker.captured, timeout=20000) as got:
        worker.capture_replay(-3, "t")
    capture, settings, tag = got.args
    assert tag == "t" and port.replay_index == -3 and port.in_hold
    assert (settings["Fluke replay frame"], settings["Fluke replay screens"]) == ("-3", "22")
    assert all(len(trace.volts) == 300 for trace in capture.traces.values())
    with qtbot.waitSignal(worker.replay_state, timeout=20000) as state:
        worker.run_action("arm")
    assert state.args == [22, 0] and not port.in_hold

def test_capture_replay_while_recording_sends_nothing_that_ends_it(qtbot, rig):     # Review Focus 2
    panel, port, worker = rig("trend")
    with qtbot.waitSignal(worker.capture_failed, timeout=20000):
        worker.capture_replay(-1, "t")
    assert port.recording and port.stopped_by is None
    assert not [line for line in port.log if line.split(" ")[0] in ("RP", "QW")]

def test_capture_replay_with_b_off_captures_a_alone(qtbot, rig):                     # Review Focus 3
    panel, port, worker = rig("scope")
    port.setup = edit_setup(port.setup, {20: b"\x00\x00"})
    with qtbot.waitSignal(worker.captured, timeout=20000) as got:
        worker.capture_replay(-1, "t")
    assert list(got.args[0].traces) == [1]
```

In `tests/desk/test_fluke190_panel.py`: `test_190_2ch_capture_replay_keeps_its_frame_index`, the same as the second test on `sim190.fake_link(model="fluke190-2ch", mode="scope")`, asserting `settings["Fluke replay frame"] == "-2"` after `capture_replay(-2, "t")` and the screens count the 190 simulator reports (10).

- [ ] **Step 2: Run them to see them fail**

Run: `python -m pytest tests/desk/test_fluke_199c.py tests/desk/test_fluke190_panel.py -q -k replay`
Expected: FAIL (`AttributeError: ... replay_state` / `capture_replay`).

- [ ] **Step 3: Implement**

- [ ] **Step 4: Run the desk Fluke tests**

Run: `python -m pytest tests/desk/test_fluke_199c.py tests/desk/test_fluke190_panel.py tests/desk/test_fluke_worker.py tests/desk/test_fluke_panel.py -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/metrideck/desk/fluke_worker.py tests/desk/test_fluke_199c.py tests/desk/test_fluke190_panel.py
git commit -m "feat(desk): fluke worker reads the replay buffer and captures a past screen"
```

---

### Task 7: Panel: Depth on the 199C, the Replay row, the partial-sweep notice

**Files:**
- Modify: `src/metrideck/desk/fluke_panel.py`
- Modify: `docs/guides/fluke-and-openlcr.md` (desktop: Depth on the 199C; the Replay row for both meters)
- Test: `tests/desk/test_fluke_199c.py`, `tests/desk/test_fluke190_panel.py`, `tests/desk/test_fluke_panel.py`

**Interfaces:**
- Consumes: Task 6's `replay_state`, `capture_replay`; the worker's `run_action("arm")`; Task 4's `Fluke partial sweep`.
- Produces:
  - `SAMPLES_199C_ITEMS`, the three labels in Global Constraints mapped to `glitch detect` / `normal` / `smooth`, with tooltip `SAMPLES_199C_TIP` = `Waveform capture size (Acquisition mode). Glitch detect: 300 min/max pairs per input. Normal / Smooth: up to 3,000 16-bit samples per input; 2,400 at 10 µs/div and slower, 1,200 at 200 ns/div. From about 100 ms/div a capture may be part of a sweep. AUTO switches glitch detect back on.`
  - `self._has_depth: bool` (setup map `190-2ch` or `199c`) replaces `self._is_190_2ch` everywhere the Depth combo is built, shown, enabled, picked, synced and checked after a write; the 190-2ch keeps `SAMPLES_190_ITEMS` and its tooltip.
  - Replay row, shown only when the profile has Replay, as a third options row under the existing two: `QLabel("Replay")`, `self.replay_spin` (`QSpinBox`, -99..0, start -1), `self.replay_count_label` (`of – screens` until read, then `of {n} screens`), `self.replay_capture_button` (`Capture frame`, tooltip `Capture this past screen into the library. On a 199C a past screen is 300 min/max pairs, whatever the Depth.`), `self.replay_live_button` (`Back to live`).
  - `_ask_replay_capture = Signal(int, object)`, connected to `worker.capture_replay` when the worker has it; `worker.replay_state` connected (when present) to a slot that sets the count label and the spin box's minimum to `-(screens - 1)` (-99 again if the count reads 0).
  - Capture frame makes a request as `capture()` does (new tag, `self.meta.take()`, `_pending` entry with `self._combo_label`) and emits `_ask_replay_capture(spin value, tag)`. Back to live emits `_ask_action("arm")`.
  - The Replay widgets are enabled under the same `free` condition as the capture buttons, and disabled while Live runs.
  - `_on_captured` tells `f"{self.display}: partial sweep, {settings['Fluke partial sweep']}"` when that key is present.

- [ ] **Step 1: Write the failing tests**

```python
def test_the_199c_panel_offers_depth_with_its_own_items(qtbot, rig):
    panel, port, worker = rig("scope")
    assert not panel.samples_combo.isHidden()
    assert [panel.samples_combo.itemText(i) for i in range(3)] == [
        "300 pts (Glitch detect)", "Up to 3,000 pts (Normal)", "Up to 3,000 pts (Smooth)"]

def test_depth_normal_on_a_199c_in_auto_writes_node_35_by_the_way_out(qtbot, library, tmp_path):
    # meter = FlukeScopeMeter(sim199c.fake_link(mode="scope", manual_register=15, auto_refuses_writes=True))
    # refresh, pick "normal" in samples_combo (setCurrentIndex + activated.emit, as the 190 test does)
    # wait for panel._settings["Acquisition"] == "normal"; then port.setup node 35 == b"\x00" and node 115 == b"\x00"

def test_depth_follows_the_meter_back_to_glitch_detect_after_auto(qtbot, rig):     # Review Focus 1
    panel, port, worker = rig("scope")
    port.setup = edit_setup(port.setup, {35: b"\x00"}); refresh(qtbot, panel, worker)
    assert panel.samples_combo.currentData() == "normal"
    port.setup = edit_setup(port.setup, {35: b"\x80"}); refresh(qtbot, panel, worker)
    assert panel.samples_combo.currentData() == "glitch detect"

def test_the_replay_row_shows_on_the_199c_and_190_2ch_only(qtbot, library, rig):
    # 199C rig: not panel.replay_capture_button.isHidden()
    # a FlukePanel on StubFlukeWorker("fluke123"): panel.replay_capture_button.isHidden()

def test_capture_frame_saves_the_past_screen_and_back_to_live_leaves_replay(qtbot, rig):
    panel, port, worker = rig("scope")
    refresh(qtbot, panel, worker)
    assert panel.replay_count_label.text() == "of 22 screens"
    panel.replay_spin.setValue(-2)
    with qtbot.waitSignal(panel.capture_saved, timeout=20000) as saved:
        panel.replay_capture_button.click()
    assert saved.args[0].settings["Fluke replay frame"] == "-2" and port.in_hold
    with qtbot.waitSignal(worker.done, timeout=20000):
        panel.replay_live_button.click()
    assert port.replay_index == 0 and not port.in_hold

def test_the_frame_picker_stops_at_the_oldest_screen_the_meter_holds(qtbot, rig):     # Review Focus 5
    panel, port, worker = rig("scope")
    assert panel.replay_spin.minimum() == -99
    refresh(qtbot, panel, worker)
    assert panel.replay_spin.minimum() == -21
    panel.replay_spin.setValue(-50)
    assert panel.replay_spin.value() == -21

def test_a_partial_sweep_capture_tells_the_person(qtbot, rig):
    panel, port, worker = rig("scope")
    port.setup, port.traces = fixture("qs_normal_100ms.bin"), {10: fixture("qw10_partial_100ms.bin")}
    refresh(qtbot, panel, worker)
    with qtbot.waitSignal(panel.capture_saved, timeout=20000):
        panel.capture("A")
    assert any("partial sweep, 813 of 2400 samples (406.5 ms of 1.2 s)" in m for m in panel.messages)
```

In `tests/desk/test_fluke190_panel.py`, extend `test_190_2ch_samples_switcher_and_live_streaming_with_save`: while Live runs, `panel.replay_capture_button.isEnabled()` is False, and before Live is on it is True.

- [ ] **Step 2: Run them to see them fail**

Run: `python -m pytest tests/desk/test_fluke_199c.py tests/desk/test_fluke190_panel.py -q`
Expected: the new tests FAIL (Depth hidden on the 199C, no Replay widgets).

- [ ] **Step 3: Implement, and update the guide**

- [ ] **Step 4: Run the desk suite**

Run: `python -m pytest tests/desk -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/metrideck/desk/fluke_panel.py tests/desk/test_fluke_199c.py tests/desk/test_fluke190_panel.py tests/desk/test_fluke_panel.py docs/guides/fluke-and-openlcr.md
git commit -m "feat(desk): depth control on the 199C and a replay row for the 199C and 190-2ch"
```

---

### Task 8: Release note, full suite, and the bench check

**Files:**
- Modify: `docs/release-notes.md` (an `## Unreleased` section at the top if there is none: Depth on the 199C, partial-sweep labels, the Replay row)
- Create: `tests/hardware/test_hw_199c_depth.py`
- Modify: `docs/hardware-notes.md` (one line under 199C-7 with the hardware run's result)

**Interfaces:**
- Consumes: `open_session("fluke199c", backup_root)` and `restore(session)` from `tests/hardware/fluke_set_hw.py` (skips unless `METRIDECK_HW_199C_PORT` is set, or when AUTO is on or a TrendPlot records); `pytestmark = pytest.mark.hardware`.

- [ ] **Step 1: Write the hardware test**

`test_hw_199c_depth_and_replay(tmp_path)`: open the session; in `try`: `set_settings({"Acquisition": "normal"}, tmp_path)`; `capture("A")` has `len(volts) in (300, 600, 1200, 1500, 2400, 3000)` and no envelope; `n = replay_status()[0]` is at least 2; `replay(-1)`; `capture("A")` has an envelope and 300 steps; the buffer's edge, which Task 7's spin limit assumes: `replay(-(n - 1))` is accepted and `replay(-n)` raises `ProtocolError`; `arm()`. In `finally`: `arm()`, then `restore(session)`.

- [ ] **Step 2: Run the whole normal suite**

Run: `python -m pytest -q`
Expected: no failures, and no skip that was not there on `main` before Task 1.

- [ ] **Step 3: Run the bench check on the real 199C (owner's meter on COM6, through the service or direct)**

Save the setup as found (`metrideck -i fluke199c fluke setup save <file>`). If `IS` says AutoRanging, leave AUTO with `metrideck -i fluke199c fluke setup recall 15`. Then:

Run: `$env:METRIDECK_HW_199C_PORT="COM6"; python -m pytest -m hardware tests/hardware/test_hw_199c_depth.py tests/hardware/test_hw_fluke_set.py -v -rs`
Expected: PASS (`test_hw_fluke_set.py` now includes the Acquisition case); skips only with the meter's own reasons.

If the buffer-edge assertion fails (the meter accepts `-n`, or refuses `-(n - 1)`), change the spin limit in `fluke_panel.py`, Task 7's test and the hardware test to what the meter does, and say so in 199C-7.

Finally load the saved setup back (`metrideck -i fluke199c fluke setup load <file>`) and check `fluke setup show` against it. Record the result line in 199C-7.

- [ ] **Step 4: Commit**

```bash
git add docs/release-notes.md docs/hardware-notes.md tests/hardware/test_hw_199c_depth.py
git commit -m "test(hw): 199C depth and replay bench check; release note"
```
