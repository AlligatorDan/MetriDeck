# I/O boards, supplies and loads in the desktop (v0.5.0), second part: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An I/O tab with controls and a terminal for one board at a time, a tab with all supplies and loads, a popup that waits for or stops the script that has them, one Safe State button for the bench, and boards in the Log.

**Architecture:** The service learns four things: to publish what changes on a board, to keep its last messages, to stop a program for good, and to send what a person types. The desktop gets two pages on top of that. Each shown board has a worker with two connections: one watches, the other makes changes and exists only while the window has control, so a crash of the window is noticed like that of any script. The supply panels move out of Meters and keep their click rules.

**Tech Stack:** Python 3.10, PySide6, `pyserial` (extra `io`), `click`, `pytest`, `pytest-qt`. No new dependency.

**Spec:** [I/O boards, supplies and loads in the desktop: design](../specs/2026-12-26-desktop-io-and-supplies-design.md), approved on 2026-12-26. Read it first; this plan does not repeat its reasons. The safety rules of boards are in the [first design](../specs/2026-12-23-aux-io-controller-design.md).

**Scope:** the whole design. Usable after Tasks 3, 8, 13, 17 and 18, which end its steps 1 to 5; Task 19 is step 6. The release of `v0.5.0` is not part of it: that waits for a check on a real board and for the owner's word.

## Global Constraints

- `src/metrideck/outputs/engine.py` is not changed. `src/metrideck/auxio/controller.py` stays below 900 lines (a test checks it; it has 801), so new logic goes into modules of its own.
- Nothing in the GUI thread waits for an instrument, the service or another program. **New dialogs are not modal** (`show()`, never `exec()`), so that the Safe State button works while they are open.
- No panel is in two tabs ([ADR 001](../../adr/001-meter-workspace.md)). Everything fits 1280×800, dark and light, with the colours and cards of the [design system](../../design-system.md).
- A typed line and a written register are for the window only: the service refuses them from a connection that is not `kind="gui"`. Python, `pytest` and the CLI get no such call.
- Numbers from the design: 2,000 messages kept for each board; 5 questions a second for the board that is shown; 30 s after leaving the tab the port is closed; free for 1 s before "wait" says so; 1,000 characters for a typed line; 125 registers or 2,000 coils in one question; no device 0; readouts of supplies once a second.
- A command that changes something is never sent twice by itself, except a safe value. MetriDeck never says "safe" for something the board has not said twice in a row.
- A click that was refused because a script has the instrument is never sent later by itself.
- Text for users: plain words, no internal names. Errors say what happened, on which instrument and output, and what to do. Text in this plan in `code` or quotation marks is meant word for word.
- Simulators only. Never open COM ports or network addresses of real devices in tests, and never act on the owner's real service or instrument list. `captures/` and `freescope-artifacts/` belong to the owner: never touch or commit them. Stage files by name.
- On the owner's PC tests use 75 % of the cores at most: `-n 15`.
- Behaviour listed **in words** under a test step is one test each, with exactly the values given there.
- After each task the whole suite has no failure that was not there before: `python -m pytest -n 15 --dist loadscope --timeout=180 -q`.
- Commits: `git -c user.name="Patrick Murray" -c user.email="scope-desk@example.invalid" commit`, ending with `Co-Authored-By: Claude Opus 5.6 <noreply@anthropic.com>`. Nothing is pushed without the owner's word.

## Review Focus

Five things the design implies and that are easy to miss. Each has its test in the task named.

1. You type `45` into a number field while the readouts refresh five times a second: what you have typed stays until you press Set or Escape (Task 10).
2. Something smokes while the popup or a result window is open: the Safe State button still works (Task 7).
3. The script's ON is already on its way to the supply when you press **Stop the script**: it ends off all the same (Task 3).
4. The answer to a typed line looks like the board's regular answer, or a late regular answer comes after it: neither counts as the state after the line (Task 14).
5. A board prints hundreds of lines a second: the window stays usable, and the terminal says how many lines it left out (Tasks 1 and 16).

## Files

| File | What it is responsible for | Task |
| --- | --- | --- |
| `src/metrideck/auxio/messages.py` (new) | The last 2,000 messages of a board, each with its cause | 1 |
| `src/metrideck/names.py` (new) | What a program is called: `ripple_test.py`, `pytest`, `Jupyter` | 2 |
| `src/metrideck/service/stopped.py` (new) | Stopping a program and keeping it stopped; the call for the window | 3 |
| `src/metrideck/desk/supplies_page.py` (new), `desk/scpi_panel.py` | The tab for supplies and loads; one row for each output | 4, 5 |
| `src/metrideck/desk/busy_popup.py` (new) | Popup, waiting, stopping, "Allow again" | 6, 13 |
| `src/metrideck/desk/safe_state.py` (new) | The button for the whole bench and its results | 7 |
| `src/metrideck/desk/demo.py`, `desk/demo_script.py` (new) | Simulated supply, load and boards; the script to try the popup with | 8, 13 |
| `src/metrideck/desk/io_worker.py` (new) | The two connections to a board, off the GUI thread | 9 |
| `src/metrideck/desk/io_page.py`, `desk/io_panel.py` (new) | List and header; outputs, inputs, commands | 10, 13 |
| `src/metrideck/auxio/check.py`, `desk/io_check.py` (new) | Testing a finished board, shared with `metrideck io check` | 11 |
| `src/metrideck/auxio/files.py` (new), `desk/add_instrument.py` | Taking in a description file; a name for a board | 12 |
| `src/metrideck/auxio/typed.py`, `auxio/registers.py` (new) | Typed lines and raw registers under the safety rules; raw values in words | 14, 15 |
| `src/metrideck/desk/io_terminal.py` (new) | Messages, the line to type, register fields | 16 |
| `src/metrideck/service/bare_port.py`, `desk/io_port.py` (new) | The terminal without a description | 17 |
| `src/metrideck/datalog/sources.py`, `definition.py`, `desk/log_tab.py` | Boards as a source; the trigger "is" | 18 |

---

## Step 1 of the design: the service

### Task 1: What a board tells the window

**Files:**
- Create: `src/metrideck/auxio/messages.py`
- Modify: `src/metrideck/auxio/controller.py`, `talk.py`, `textlink.py`, `modbus.py`, `types.py` (`BoardLink`), `wire.py`, `client.py`; `src/metrideck/service/boards.py`, `server.py`
- Test: `tests/auxio/test_messages.py`, `tests/service/test_io_window.py`

**Interfaces:**
- Produces, in `messages.py`:
  - `Cause = Literal["connect", "routine", "command", "typed"]`
  - `Message(number: int, at: float, way: str, text: str, cause: Cause, about: str = "")`, frozen. `way`: `>` sent, `<` understood, `?` fits nothing in the file, `!` a failure in plain words. `at` is the time of day. `about`: what the message is for, such as `fan = 40`
  - `Messages(keep: int = 2000)` with `add(way, text, cause, about="") -> None` and `after(number: int, limit: int = 500) -> tuple[list[Message], int]`: the oldest first, and how many newer than `number` are no longer kept. Safe for threads
- Produces, elsewhere:
  - `BoardLink.about: str`, set by both links before each exchange
  - `IoController(..., on_change: Callable[[], None] | None = None)`, `IoController.messages`, `IoController.let_go(session: str) -> None`
  - Requests `io_watch {after}` (header `view`, `missed`; the messages as JSON in the payload) and `io_let_go`
  - `IoClient.watch(after: int) -> Watched` and `IoClient.let_go() -> None`; `Watched(view: IoView, messages: tuple[Message, ...], missed: int)` in `types.py`

- [ ] **Step 1: Write the failing tests.** In `tests/auxio/test_messages.py`:

```python
def test_each_message_says_what_caused_it():
    rig = Rig()
    rig.io.set(rig.session(), "fan", 40)
    got, missed = rig.io.messages.after(0)
    said = {(m.way, m.text): m for m in got}
    assert said[">", "FAN 40"].cause == "command" and said[">", "FAN 40"].about == "fan = 40"
    assert said[">", "ID?"].cause == "connect" and said[">", "STATUS?"].cause == "routine"
    assert [m.number for m in got] == list(range(1, len(got) + 1)) and missed == 0


def test_only_the_last_ones_are_kept_and_the_rest_is_counted():
    m = Messages(keep=2000)
    for n in range(2500):
        m.add("?", f"line {n}", "routine")
    first, missed = m.after(0)
    assert (first[0].text, len(first), missed) == ("line 500", 500, 500)
    assert m.after(2499)[0][0].text == "line 2499"
```

  In words: a line that fits nothing is `?`; a missing answer is `!` with the text of the error; a board that does not answer `ID?` still shows `>` `ID?` and `!` with cause `connect`; Modbus messages are hex and their `about` names channel and value; 300 printed lines a second for 10 s leave `read` and the signs of life on time.

  In `tests/service/test_io_window.py`, with `make_io`: a subscriber hears an event when contact, controller, lock or the state of an output changes, and none while only `t_board` changes; `io_watch` gives view and messages in one answer, also while a script's `set` waits for a slow board; numbers go on after `after`; `let_go` closes the port at once (`rig.board` has no open stream), is refused with `dut_power is not at its safe value` while it is on, and with `ripple_test.py uses it` while that program has it open.
- [ ] **Step 2: Run them.** `python -m pytest tests/auxio/test_messages.py tests/service/test_io_window.py -q`. Expected: no module `metrideck.auxio.messages`.
- [ ] **Step 3: Implement the messages.** `Talk` sets the link's `trace` whenever it makes a link and gives the cause by the method it calls: `set`, `run` and `make_safe` are `command`, `open` is `connect`, everything else `routine`. `metrideck io try` keeps using `trace` directly.
- [ ] **Step 4: Implement `on_change`.** Compare `(contact, latched, stop_revision, controller, each output's state, note)` after every piece of work and after open, end, Safe State and rearm; call without the controller's lock, and only if it differs. The service passes `_slot_changed`.
- [ ] **Step 5: Implement `io_watch`, `io_let_go` and the client.** `io_watch` never waits for the board. `io_let_go` ends the session like `io_end` and closes the port without the 30 s.
- [ ] **Step 6: Run the tests and the whole suite.** Expected: all pass.
- [ ] **Step 7: Commit** `feat(auxio): the service keeps a board's messages and says when it changes`.

---

### Task 2: Programs have names

**Files:**
- Create: `src/metrideck/names.py`
- Modify: `src/metrideck/auxio/driver.py:186`, `src/metrideck/outputs/driver.py` (the default `"python"`), `src/metrideck/scope.py:765`, `src/metrideck/instruments/fluke/scopemeter.py:498`, `src/metrideck/instruments/openlcr/driver.py:365`
- Test: `tests/test_names.py`

**Interfaces:**
- Produces: `program_name() -> str`, used wherever a program gives no name

- [ ] **Step 1: Write the failing test**

```python
@pytest.mark.parametrize("argv0, worker, name", [
    (r"C:\bench\ripple_test.py", False, "ripple_test.py"), ("/home/me/soak.py", False, "soak.py"),
    ("/venv/bin/pytest", False, "pytest"), (r"C:\venv\Scripts\pytest.exe", False, "pytest"), (r"C:\py\Lib\site-packages\pytest\__main__.py", False, "pytest"),
    ("-c", True, "pytest"), (r"C:\bench\ripple_test.py", True, "ripple_test.py"),
    ("/x/ipykernel_launcher.py", False, "Jupyter"), ("", False, "python"), ("-c", False, "python")])
def test_a_program_is_called_by_its_file(monkeypatch, argv0, worker, name):
    monkeypatch.setattr(sys, "argv", [argv0])
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0") if worker else monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    assert program_name() == name
```

  In words: a script that opens a supply and one that opens a board appear in the service's status under their file name; a name that is given (`name="soak"`) is kept.
- [ ] **Step 2: Run it.** `python -m pytest tests/test_names.py -q`. Expected: no module `metrideck.names`.
- [ ] **Step 3: Implement `program_name()`**, which understands both kinds of path on both systems, and use it in the five places. The scope and the meters showed the name without `.py` until now; tests that name it are adapted.
- [ ] **Step 4: Run the whole suite.** Expected: all pass.
- [ ] **Step 5: Commit** `feat: a program is known by its file name`.

---

### Task 3: Stopping a program

**Files:**
- Create: `src/metrideck/service/stopped.py`
- Modify: `src/metrideck/service/server.py` (`_Conn`, `_ops`, `_serve`, `status_v2`, `FEATURES`), `src/metrideck/service/boards.py`, `src/metrideck/auxio/controller.py` (`end_session`), `.github/workflows/ci.yml` (the random test beside `test_stop_at_any_time.py`, with 400 numbers)
- Test: `tests/service/test_stop_a_program.py`, `tests/service/test_stop_a_program_at_any_time.py`, `tests/service/conftest.py` (`as_process`)

**Interfaces:**
- Consumes: `bench.power_off_of(pid, engines)`, `BenchResult`, `endpoint.process_alive(pid)`; from the engine `set_keep_outputs_on(session, keep)`, `end_session(session, clean=False)`, `open_session(...)`
- Produces, in `stopped.py`:
  - `StoppedProgram(pid: int, name: str, at: float)`, frozen
  - `StoppedPrograms(alive: Callable[[int], bool] = process_alive)`: `stop(pid, name) -> StoppedProgram`, `allow(pid) -> None`, `refuses(pid: int, op: str, header: Mapping) -> str` (empty: it may), `forget_ended() -> bool`, `all() -> list[StoppedProgram]`
  - For the window: `stop_program(instrument: str, controller: str, pid: int) -> Stopping` with `Stopping(program: StoppedProgram, results: tuple[BenchResult, ...])`, and `allow_again(pid: int) -> None`
- Produces, elsewhere: requests `stop_program {instrument, controller, pid}` and `allow_program {pid}`, feature `stop_program`; status 2 has `"stopped": [{"pid", "name", "at"}]`; `IoController.end_session(..., even_if_kept: bool = False)`
- In tests: `as_process(pid)`, a context manager in which new connections give that PID; the service takes it for a living process until `as_process.ends(pid)`

- [ ] **Step 1: Write the failing tests** in `tests/service/test_stop_a_program.py` (`bench` as in `test_bench_safe.py`)

```python
def test_a_stopped_script_loses_everything_and_stays_stopped(bench, as_process):
    with as_process(4120):
        supply = OutputClient.connect(bench.rig.endpoint, "psu1", name="ripple_test.py")
        board = bench.rig.client("ripple_test.py", keep_outputs_on=True)
    supply.status()
    supply.apply("CH1", on=True)
    board.set("dut_power", "on")
    done = stop_program("psu1", supply.session, 4120)
    assert done.program.name == "ripple_test.py"
    assert {outcomes(done.results)[key] for key in (("psu1", "CH1"), ("fixture", "dut_power"))} == {"confirmed"}
    for change in (lambda: supply.apply("CH1", on=True), lambda: board.set("dut_power", "on")):
        with pytest.raises(ControlEnded, match=r"stopped from the MetriDeck window at \d\d:\d\d:\d\d"):
            change()
    supply.status(), supply.apply("CH1", on=False), supply.safe_state(), board.refresh(), board.all_safe()  # still works


def test_if_somebody_else_has_it_by_now_nothing_is_stopped(bench, as_process):
    with as_process(4120):
        first = OutputClient.connect(bench.rig.endpoint, "psu1", name="a.py")
    first.status(), first.apply("CH1", on=True)
    with pytest.raises(StaleDecision):
        stop_program("psu1", "another-session", 4120)
    assert bench.rig.power["psu1"].is_on("CH1")
```

  In words, one test each:
  - The supply is off before the relay opens; with a supply that does not answer the relay opens after 2 s at most, and the supply's output stands first in the results as `failed`.
  - An ON that is on its way when the program is stopped (`paused_at("OUTP CH1,ON")`) ends off, and the script gets the error with the time.
  - A second connection of the same process, opened after the stop, may look, switch off and use Safe State, and nothing else. Another process is not affected.
  - The script's oscilloscope and meter go on working.
  - `allow_again(4120)`: the same connections can change things again after a new look. When the process ends, the entry disappears from the status within 3 s, and a new program with the same PID is not stopped.
  - A request from a connection that is not `kind="gui"` is refused, and so is stopping the window's own PID: `that is this window itself`.
  - A program that gives PID 0 is known by its connection: only that one is stopped.
  - Two windows that stop the same program at once both get an answer.
- [ ] **Step 2: Run them.** `python -m pytest tests/service/test_stop_a_program.py -q`. Expected: no module `metrideck.service.stopped`.
- [ ] **Step 3: Implement the gate.** One place, in `_serve` before the handler. Refused for a stopped program: `out_apply` and `out_apply_load` unless `on` is `false`, `out_rearm`, `out_override`, `out_acknowledge_off`, `out_keep`, `io_set`, `io_run`, `io_check_timer`, `io_rearm`, `io_line`, `io_write_register`, `io_let_go`. An error of a request that was under way when the program was stopped gets the same text: `ripple_test.py was stopped from the MetriDeck window at 12:04:40. Nothing it sends is carried out until you allow it again there or start it anew.`
- [ ] **Step 4: Implement the stop.** In this order: check the controller; mark the PID; on every connection of that PID end the engine sessions side by side (`keep` off first) and the board sessions with `even_if_kept=True` and `power_off_of(pid)`; wait until each is off or safe, at most as long as a bench-wide Safe State may take; results from the views, `failed` first. Then each connection gets a new session, its urgent connection the same one, so that looking, OFF and Safe State go on working.
- [ ] **Step 5: Run the tests.** Expected: pass.
- [ ] **Step 6: Write the random test** in `tests/service/test_stop_a_program_at_any_time.py`, on the pattern of `test_stop_at_any_time.py`: a number stands for one bench (a supply, a load, one or two boards), a script on its own thread that switches them in random order, opened with or without `keep_outputs_on`, a fault of a supply or board, and the moment of the stop. The rules: everything the script had on is off or named; supplies first, relays 2 s later at the latest (1.5 s to spare); nothing the script sends afterwards changes an output; another program's outputs stay as they are. `MANY = int(os.environ.get("METRIDECK_RANDOM_PROGRAM_STOPS", "80"))`.
- [ ] **Step 7: Run it with 3,000 numbers once,** then the whole suite. Expected: no failure. Correct what it finds, with a test of its own in Step 1's file.
- [ ] **Step 8: Commit** `feat(service): a window can stop a script, and it stays stopped`.

---

## Step 2 of the design: Supplies & Loads

### Task 4: The tab

**Files:**
- Create: `src/metrideck/desk/supplies_page.py`
- Modify: `src/metrideck/desk/meters_page.py` (supplies and the methods at lines 328 to 368 move out), `meter_deck.py`, `window.py` (`TABS`, wiring, `_outputs_settled`), `instruments_page.py`
- Test: `tests/desk/test_supplies_page.py`; `test_meters_page.py`, `test_output_closing.py`, `test_window.py` adapted

**Interfaces:**
- Produces, in `supplies_page.py`:
  - `is_supply(model: str) -> bool`: `power_stimulus` or `electronic_load` among its capabilities
  - `SuppliesPage(config: DeskConfig)`; `panels: dict[str, ScpiInstrumentPanel]`; `set_instruments(items: list[InstrumentConfig])`, `set_status(status: dict | None, me_pid: int)`, `select(ident: str)` (scrolls to it), `panel_for(ident)`, `set_watched(idents: set[str])`, `on_tab_entered()`, `on_tab_left()`, `set_demo(bool)`, `apply_theme(bool)`, `stop_workers() -> bool`, `shutdown() -> bool`
  - Signals `message(str)`, `readings_updated(str, dict)`, `instruments_changed()`, `panel_leaving(str)`, `panel_closing(str)`
  - For closing, unchanged from `MetersPage`: `fence_outputs`, `unfence_outputs`, `assess_outputs`, `assessing_outputs`, `switch_outputs_off`, `switching_outputs_off`, `outputs_left_on(*, unconfirmed=True)`, `outputs_to_confirm`, `confirm_outputs_off`. Task 13 gives the I/O page the same nine
- Produces, in `window.py`: `TABS = ("Waveforms", "Meters", "Supplies & Loads", "Log", "Analyse", "Report", "Library")` (Task 10 adds `"I/O"` after it); `MainWindow.show_instrument(ident: str)`, which opens the tab an instrument belongs to and replaces `_show_meter`

- [ ] **Step 1: Write the failing tests** in `test_supplies_page.py`. In words: a supply and a load from the instrument list are both on the page, in the list's order, and in no panel of Meters; the readouts are asked once a second while the tab is open and stop when it is left; with a tile of the supply in the watch deck and Live on, they go on while Meters is shown; a click on that tile, on its chip in Waveforms and on its row under All instruments opens the new tab and scrolls to it; removing a supply from the list that is on says so in the status bar, as today; a supply that does not answer keeps its card with `UNKNOWN` and the reason; no supply in the list: `No power supply or electronic load yet.` with **+ Add instrument…**; the page also works when the service names a supply that the list does not have.
- [ ] **Step 2: Run them.** `python -m pytest tests/desk/test_supplies_page.py -q`. Expected: no module.
- [ ] **Step 3: Move the panels.** Meters keeps instruments with `scalar_meter` that are no supply. The deck still gets the supplies for its tiles, and their readings from `readings_updated`. The bench page takes `collections.ChainMap(meters_page.panels, supplies_page.panels)`, so All instruments and Capture all stay as they are.
- [ ] **Step 4: Let the window ask the new page when it closes.** `_outputs_settled` and `_end_output_close` use `self.supplies_page`; order and texts stay.
- [ ] **Step 5: Run the whole suite.** Expected: all pass; `test_output_closing.py` and `test_output_clicks.py` pass with no change to what they assert.
- [ ] **Step 6: Commit** `feat(desk): supplies and loads have a tab of their own`.

---

### Task 5: One row for each output

**Files:**
- Modify: `src/metrideck/desk/scpi_panel.py` (`_build_ui`, `_build_psu_section`, `_build_switch_only_card`, `_build_load_section`, `_build_latch_row`, `_paint_outputs`)
- Test: `tests/desk/test_output_rows.py`; `test_output_panel.py`, `output_rig.py` adapted to the new widgets

**Interfaces:**
- Consumes: the click rules of the panel (`_on_press`, `_held`, `_on_token`, `_decided`), which do not change
- Produces: `ScpiInstrumentPanel.row_of(channel: str) -> QWidget`, and one **Read** button in the card's head instead of one for each output

- [ ] **Step 1: Write the failing tests.** In words: a supply with three outputs is one card with three rows, each with name, state, `OFF` and `ON` side by side (the one that is true is marked), V, A and W, and the two boxes with **Apply**; an output that can only be switched has no readout and the note `cannot report itself`; the load has its mode and level; voltage, current and power stand in the same columns in every row; at 1280×800 the card of an SPD3303X is at most 1,240 px wide and 200 px high and nothing is cut; **Confirm OFF** appears in the row it is about; after a Safe State the head says who and when, with **Enable outputs again**.
- [ ] **Step 2: Run them.** Expected: fail (`row_of` is missing).
- [ ] **Step 3: Rearrange the widgets.** Only where they are, not what a click does. The two buttons keep their gestures: ON is checked when the output is on.
- [ ] **Step 4: Run the desktop tests, then the whole suite.** Expected: `test_output_clicks.py`, `test_engine_tracker.py` and `test_output_closing.py` pass unchanged.
- [ ] **Step 5: Commit** `feat(desk): supplies and loads in rows`.

---

### Task 6: The popup

**Files:**
- Create: `src/metrideck/desk/busy_popup.py`
- Modify: `src/metrideck/desk/scpi_panel.py` (override code goes, `busy` signal), `supplies_page.py`, `window.py` (`_on_override`, `_on_ask_release`), `status.py`
- Test: `tests/desk/test_busy_popup.py`; `test_output_panel.py` (override tests go)

**Interfaces:**
- Consumes: `stop_program`, `allow_again`, `Stopping` (Task 3); the published status
- Produces, in `busy_popup.py`:
  - `Holder(instrument: str, title: str, session: str, name: str, pid: int)`, frozen; `holder_of(status: dict | None, ident: str, me_pid: int) -> Holder | None`, from `outputs` or `io` of that instrument; `also_controlled(status, holder) -> list[str]`, such as `["the supply spd3303x"]`
  - `BusyPopup(holder: Holder, also: list[str], what: str)`: `text() -> str`, `buttons() -> list[QPushButton]`, `show_results(Stopping)`, `ask_again(Holder, also)`; signals `wait()`, `stop()`, `cancelled()`
  - `Busy(QObject)`, one for the window: `ask(ident: str, what: str)`, `set_status(status, me_pid)`, `note_of(ident) -> str`, `stop(ident)`, `do_not_wait(ident)`, `allow(pid)`; signals `changed()`, `message(str)`
  - `StoppedBar(busy: Busy)`: the line `ripple_test.py is stopped` with **Allow again**, at the top of a tab
- Produces, in `scpi_panel.py`: signal `busy(str)`, with what was clicked: `CH1`, `the input`; in `supplies_page.py`: signal `busy(str, str)` (instrument, what)

- [ ] **Step 1: Write the failing tests**

```python
def test_the_popup_says_who_has_it_and_what_stopping_does(qtbot):
    popup = BusyPopup(Holder("fixture", "fixture", "ab12-1", "ripple_test.py", 4120), ["the supply spd3303x"], "dut_power")
    qtbot.addWidget(popup)
    assert popup.text() == (
        "ripple_test.py is using fixture\n"
        "It also controls the supply spd3303x. Your change to dut_power was not sent.\n"
        "Stopping it switches its supplies and loads off first, then puts its boards at their safe values.\n"
        "The script ends with an error.")
    assert [b.text() for b in popup.buttons()] == ["Wait until it is done", "Stop the script", "Cancel"]
    assert not popup.isModal()
```

  In words, one test each, with the panels of `output_rig.py` and a published status:
  - ON and Apply bring it up when a script controls the supply, also if the script took it between press and release, or if the service says so before the status does. The command was not sent. OFF, Safe State, Read and Confirm OFF never bring it up.
  - What an ended program left on: no popup.
  - **Wait:** the card says `Waiting for ripple_test.py` with **Stop the script** and **Do not wait**. Free for 0.9 s and taken again: it goes on waiting, with the new name. Free for 1 s: card and status bar say `spd3303x is free again. Click again to change it.`, and nothing is sent.
  - **Stop:** the request runs on another thread, and the popup lists each result, what may still be on first. If another program has it by then, the popup asks again with the new name, and nothing was stopped.
  - The service is gone, or is older than this window: the popup says so and offers **Cancel** only.
  - `ripple_test.py is stopped` with **Allow again** disappears when the status does not name it any more.
  - Two instruments of one script: after a stop neither card waits any longer.
  - The status bar has no **Ask to release** and no **Override** while a supply is shown; for a scope and a meter both are as before.
- [ ] **Step 2: Run them.** `python -m pytest tests/desk/test_busy_popup.py -q`. Expected: no module.
- [ ] **Step 3: Implement popup, waiting and stopping.** `Busy` works from the published status only; the second of waiting is a single-shot `QTimer` that every other controller stops.
- [ ] **Step 4: Take Override out of the panel** (`override_question`, `override` and `_override_target` for outputs) and out of the window. `out_override` stays in the service: the engine is not changed, and an older window may still use it.
- [ ] **Step 5: Run the whole suite.** Expected: all pass.
- [ ] **Step 6: Commit** `feat(desk): wait for a script or stop it, instead of Override`.

---

### Task 7: The Safe State button

**Files:**
- Create: `src/metrideck/desk/safe_state.py`
- Modify: `src/metrideck/desk/window.py`, `supplies_page.py`
- Test: `tests/desk/test_safe_state_button.py`

**Interfaces:**
- Consumes: `bench.ask_the_service(name: str) -> BenchStop`
- Produces: `SafeStateButton(ask: Callable[[str], BenchStop] = ask_the_service)`, signals `finished(object)` (a `BenchStop`) and `failed(str)`; `SafeStateWindow` with `show_stop(stop)`, `show_error(text)`, `set_status(status)`, signal `enable(str, object)` (instrument, number of the lock that was shown: up to 48 bits, which a Qt `int` turns into 0); `SuppliesPage.enable(ident: str, revision: int)`

- [ ] **Step 1: Write the failing tests.** In words:
  - The button stands at the right end of the tab bar on every tab as soon as the instrument list has a supply, a load or a board, and not without one.
  - One click calls `ask("MetriDeck")` once on a thread of its own, at once and without a question, also while every thread of the pool is busy, a capture runs, or the popup, the result window, a check or the Add dialog is open. A second click during the first is another call.
  - The result window lists each output, `failed` first: `spd3303x CH1: MAY STILL BE ON. no answer`; then `was told to go off and cannot report itself: look at it`; then `is off`, or for a board `is at its safe value`. It says that everything is locked.
  - An error of the whole call: `SAFE STATE FAILED, outputs may still be on. Switch them off at the instruments.` and the reason.
  - **Enable again** for each instrument, active once the status shows its lock, enables that one only, also with the lock number `2**47`. After another Safe State it does nothing and says `there has been another Safe State since`.
  - There is no button that enables all of them.
  - The window is closed while the call runs: the call is finished first.
- [ ] **Step 2: Run them.** Expected: no module.
- [ ] **Step 3: Implement it.** `tabs.setCornerWidget(button, Qt.TopRightCorner)`. A `threading.Thread` for each click, results by a queued signal. The older questions of the window (delete a capture, close MetriDeck) are modal and stay so: while one is open the button waits, as every button does. The guide says so and names `metrideck safe` (Task 19).
- [ ] **Step 4: Run the whole suite.** Expected: all pass.
- [ ] **Step 5: Commit** `feat(desk): one Safe State button for the whole bench`.

---

### Task 8: Supply, load and a script in the demo

**Files:**
- Create: `src/metrideck/desk/demo_script.py`
- Modify: `src/metrideck/desk/demo.py`, `launch.py` (`main`), `supplies_page.py`; `tools/build_windows_bundle.py` (`HIDDEN_IMPORTS`)
- Test: `tests/desk/test_demo.py`, `test_demo_workflow.py`

**Interfaces:**
- Produces: `SIMULATED_SUPPLY = InstrumentConfig("spd3303x", "siglent-spd3303x", address="tcp://192.0.2.10:5025")`, `SIMULATED_LOAD = InstrumentConfig("sdl1020x", "siglent-sdl1020x", address="tcp://192.0.2.11:5025")` (addresses that belong to nobody: only labels); `METRIDECK_PROFILES_DIR` among the demo's `ENV_KEYS`, set to `profiles` in the demo's folder; `demo_script.main() -> int` and `demo_script.command() -> list[str]`

- [ ] **Step 1: Write the failing tests.** In words: the demo's service has both instruments as `SimInstrument`s and the panels use them through the service, not a simulator of their own; CH1 is switched on by a click and read back; the owner's instrument list, profile folder and service are not touched (their folders are watched during the test); **Demo script** in the demo bar starts another process, which appears as `demo_script.py`, switches CH1 on at 5 V and 0.5 A, reads it once a second and ends by itself after 60 s with everything off; stopping it with the popup works; leaving the demo ends the process.
- [ ] **Step 2: Run them.** `python -m pytest tests/desk/test_demo.py tests/desk/test_demo_workflow.py -q`. Expected: fail.
- [ ] **Step 3: Implement it.** `command()` is `[python, "-m", "metrideck.desk.demo_script"]`, and in the packaged program `[sys.executable, "--demo-script"]`, which `desk.launch.main` hands on. The packaged program's own test starts it once. The button says `Demo script is running` meanwhile.
- [ ] **Step 4: Run the whole suite.** Expected: all pass.
- [ ] **Step 5: Look at it.** Start the demo, click through the tab, wait and stop. Take pictures in dark and light at 1280×800 and correct what does not fit.
- [ ] **Step 6: Commit** `feat(demo): a supply, a load and a script that uses them`.

---

## Step 3 of the design: the I/O tab without the terminal

### Task 9: Two connections to a board

**Files:**
- Create: `src/metrideck/desk/io_worker.py`
- Modify: `src/metrideck/auxio/access.py`, `controller.py` (`open_session`), `src/metrideck/service/boards.py` (`hello`)
- Test: `tests/desk/test_io_worker.py`, `tests/auxio/test_controller.py`

**Interfaces:**
- Consumes: `IoClient.connect(endpoint, id, name="MetriDeck", kind="gui", expect=...)`, `IoClient.watch`, `let_go`; `IoDriver(profile, client, instrument_id=..., where=...)`
- Produces:
  - `Done(number: int, what: str, result: Any, error: str, held: bool)`, frozen. `held`: refused because another program controls the board
  - `BoardWorker(config: InstrumentConfig, *, connect: Callable[..., IoClient] = ...)`: `start() -> BoardWorker`, `watch(on: bool)`, `ask(what: str, fn: Callable[[IoDriver], Any]) -> int`, `make_safe(*, lock: bool) -> int`, `let_go() -> int`, `connect_again()`, `in_control() -> bool`, `shutdown(timeout_s: float = 2.0) -> bool`
  - Its signals: `described(object)` (the `IoProfile` in force), `seen(object)` (`Watched`), `failed(str)`, `done(object)` (`Done`), `control(bool)`
  - `IoController.open_session(..., window: bool = False)`, set for `kind="gui"`
  - `IoController.all_safe(session)` from another connection of the program in control (same PID, not 0) is no Safe State: no lock, as if that connection had asked. What the program asked for before it is not carried out any more (`StaleDecision`)

- [ ] **Step 1: Write the failing tests** against the service of `tests/service/io_rig.py`. In words:
  - `watch(True)` connects and gives `described` once, then `seen` five times a second. A `set` that takes the board 3 s does not hold it up.
  - `ask("dut_power", lambda d: d.set("dut_power", "on"))` gives control to the window. `d.set("dut_power", "off")` afterwards: once the board has said so twice the window lets go, and a script can change the board. A board without outputs is let go at once.
  - A script that wants to change it meanwhile hears `fixture is controlled by the MetriDeck window (dut_power is on). Set it to its safe value there, or close the window.`
  - `watch(False)` with everything safe ends both connections, and the port is closed 30 s later (clock of the controller). With `dut_power` on the changing connection stays.
  - The process of the window ends without a word (`abort` on both): the board is safe.
  - `make_safe` runs on a connection and thread of its own, also while a `set` hangs. `make_safe(lock=False)` with the window in control does not lock the board, and a `set` that was still waiting is not carried out afterwards. With a script in control it is a Safe State, as today.
  - The service ends and comes back: `failed` with a sentence, then `described` and `seen` again without a click, unless `let_go` was asked for.
  - `shutdown` returns within 2 s with a board that does not answer, and says False if a thread is still busy.
- [ ] **Step 2: Run them.** `python -m pytest tests/desk/test_io_worker.py -q`. Expected: no module.
- [ ] **Step 3: Implement it.** Two threads, each with its own connection, and one more for each `make_safe`. The changing one is opened with the first `ask`, works through a queue, and after each job, and once a second, looks at the view: nothing in the queue and every output `safe`, or `sent` with `asked == safe`: `close(clean=True)`. Only that thread decides this, so a new `ask` cannot come between.
- [ ] **Step 4: Run the whole suite.** Expected: all pass.
- [ ] **Step 5: Commit** `feat(desk): a board's connections, off the window's thread`.

---

### Task 10: The page and its controls

**Files:**
- Create: `src/metrideck/desk/io_page.py`, `src/metrideck/desk/io_panel.py`
- Modify: `src/metrideck/desk/window.py` (`TABS`, `show_instrument`), `status.py`, `instruments_page.py`, `safe_state.py`
- Test: `tests/desk/test_io_page.py`, `tests/desk/test_io_panel.py`

**Interfaces:**
- Consumes: `BoardWorker`, `Done`, `Watched`; `IoProfile` with `outputs`, `inputs`, `actions`; `Output.wanted(value)`; `Busy.ask(ident, what)`
- Produces:
  - `IoPage(config: DeskConfig, make_worker: Callable[[InstrumentConfig], BoardWorker] | None = None)`: `panels: dict[str, IoPanel]`, `set_instruments`, `set_status`, `select(ident)`, `current() -> str | None`, `enable(ident, revision)`, `on_tab_entered`, `on_tab_left`, `apply_theme`, `stop_workers`, `shutdown`; signals `message(str)`, `busy(str, str)` (instrument, what), `add_requested()`
  - `IoPanel(config, worker)`: `set_profile(IoProfile)`, `show_view(IoView)`, `show_done(Done)`; rows `OutputRow`, `InputRow`, `CommandRow` by name in `outputs`, `inputs`, `commands`
  - `status.board_view(public: dict | None) -> tuple[str, str]`: colour (`grey`, `green`, `amber`, `red`) and words

- [ ] **Step 1: Write the failing tests for the panel.** It gets the profile of `TEXT`, views and no service: `view(**values)` makes an `IoView` with these readings, `io_panel.asked` is what the fixture's worker was asked for

```python
def test_what_you_type_stays_while_the_readouts_refresh(io_panel, qtbot):
    row = io_panel.outputs["fan"]
    row.field.setFocus()
    qtbot.keyClicks(row.field, "45")
    for value in (100.0, 99.0, 100.0):
        io_panel.show_view(view(fan=value))
    assert row.field.text() == "45" and row.reading.text() == "100 %" and io_panel.asked == []
    qtbot.keyClick(row.field, Qt.Key_Return)
    assert io_panel.asked == [("fan", 45.0)]
```

  In words, for outputs:
  - Up to four named values are buttons side by side with the names of the file; from five on a list with **Set**. The button of the value the board reports is marked; none while it is `UNKNOWN`.
  - A number has field, unit and **Set**. `101` and `fast` are not sent: the row says `fan must be 0 to 100 %`.
  - Large: what the board says. After `on` was sent and before the board has said so: the old value. Cannot report itself: `told on, cannot report itself`. Nobody knows: `UNKNOWN`. Away from the safe value: marked, with `safe: off`.
  - A failed change stands under its row until the next change of that output.
  - A board that is locked or has no contact has its set buttons off, and says why. **All safe** is never off.
  - No timer in the board: `stays on if this PC fails` in the header, otherwise `goes safe by itself after 2 s`.

  For inputs and commands: a number with `min` and `max` has a bar; `fault: open` is the word `open` in red and no number; a value older than `stale_s` is not shown as current; `move` has a field `steps` and **Run**, and the values of its reply stand beside it; a missing parameter is said in the row; a board without outputs, or without commands, has no empty box for them; fifty channels scroll, and the header stays.
- [ ] **Step 2: Write the failing tests for the page,** with a real service. In words: choosing a board connects to it, leaving the tab lets go as in Task 9; the dots and the words of the header are grey `not connected`, green `connected`, amber `locked by the Safe State of … at …` or `has an error`, red `no contact since …`, `its description file cannot be used: …`; **Disconnect** frees the port at once and the page stays disconnected until **Connect**, also after another tab was open; it says why it does nothing if `dut_power` is on; two boards: only the chosen one is asked; long names are shortened with the full text as a tooltip; **Enable again** in the header and in the result window of Safe State; the last error stands at the bottom, **All errors…** opens the last 100; no board yet: `No I/O board yet.` with **+ Add board…**; a board has a chip in Waveforms that opens this tab, and no row under All instruments.
- [ ] **Step 3: Run both.** Expected: no module.
- [ ] **Step 4: Implement panel and page.** `TABS` gets `"I/O"` after `"Supplies & Loads"`. The controls take the whole width until Task 16.
- [ ] **Step 5: Run the whole suite.** Expected: all pass.
- [ ] **Step 6: Commit** `feat(desk): an I/O tab with outputs, inputs and commands`.

---

### Task 11: Check a board

**Files:**
- Create: `src/metrideck/auxio/check.py`, `src/metrideck/desk/io_check.py`
- Modify: `src/metrideck/cli_io.py` (`check`, `_look_for_its_timer` move), `src/metrideck/desk/io_page.py`
- Test: `tests/auxio/test_check.py`, `tests/desk/test_io_check.py`, `tests/service/test_io_cli.py` unchanged

**Interfaces:**
- Consumes: `IoDriver.status`, `set`, `check_timer`, `all_safe`
- Produces: `CheckResult(read_back: dict[str, Value | None], goes_safe_by_itself: bool | None, to_confirm: list[str], problems: list[str])`, frozen; `check_board(drv: IoDriver, wanted: Mapping[str, Value], say: Callable[[str], None]) -> CheckResult`; `CheckDialog(profile: IoProfile, where: str)` with `say(text: str)`, `show_result(CheckResult)`, `result_text() -> str` and the signal `start(object)` (the wanted values)

- [ ] **Step 1: Write the failing tests.** In words: `check_board` on a simulated board with a timer, without one, with one that is stuck, and with an output that cannot report itself gives the four results that `metrideck io check` gives today, word for word; an exception in the middle still makes everything safe; the dialog lists every output with a tick and a value, none ticked at the start, and says `This switches the outputs you tick.`; **Start** is off without a tick; each step appears as it happens; **Copy result** gives one line for each row of the guide's table, with the date, the name of the board and its connection; closing the dialog during the check ends it with everything safe; a script has the board: the popup, and nothing was switched.
- [ ] **Step 2: Run them.** Expected: no module `metrideck.auxio.check`.
- [ ] **Step 3: Move the logic** out of `cli_io.py` and build the dialog on `worker.ask("a check", ...)`.
- [ ] **Step 4: Run the whole suite.** Expected: all pass; `test_io_cli.py` without a change.
- [ ] **Step 5: Commit** `feat(desk): check a finished board from the window`.

---

### Task 12: Adding a board, and a changed file

**Files:**
- Create: `src/metrideck/auxio/files.py`
- Modify: `src/metrideck/desk/add_instrument.py`, `io_page.py`, `io_worker.py`
- Test: `tests/auxio/test_files.py`, `tests/desk/test_add_instrument.py`, `tests/desk/test_io_page.py`

**Interfaces:**
- Consumes: `load_io_profile(path)`, `user_profiles_dir()`, `REGISTRY.reload()`, `registry.add_instrument(model, port, id=..., address=...)`
- Produces: `take_in(path: Path, *, replace: bool = False) -> IoProfile`, which raises `ValueError` for a file that cannot be used and `FileExistsError` if the folder has a file of that name with another content; `AddInstrumentDialog.name_edit` and `file_button`; `BoardWorker.use_new_file() -> int`; `file_has_changed(profile: IoProfile) -> bool` in `files.py`

- [ ] **Step 1: Write the failing tests.** In words:
  - `take_in` checks before it copies; the same file again changes nothing; a file whose `id` another file already has is refused with both names; a failed copy leaves the old file whole.
  - **From a file…** in the dialog: a mistake is shown with its reason and nothing is copied; a file that would be replaced is asked about in the dialog itself, with both paths; afterwards its board is chosen in the list of models, and after **Add** it can be used without restarting the service.
  - The field `Name` is empty at the start with the default as a hint (`bench-fixture`, then `bench-fixture-2`); `left fixture` and a name that is taken are refused with what is allowed.
  - **Edit file** opens the file with `QDesktopServices.openUrl`.
  - The file has changed on disk: within 2 s the header says `Its description file has changed.` with **Use the new file**. A mistake in it: the reason, and the board goes on with the old one. All in order: the panel shows the new channels. `dut_power` is on, or a script has the board: it says why it waits.
- [ ] **Step 2: Run them.** Expected: fail.
- [ ] **Step 3: Implement it.** `use_new_file` reads and checks the file on the worker's thread, then closes both connections and connects anew: the service takes the new file as it does today (`after_a_change_of_its_file`).
- [ ] **Step 4: Run the whole suite.** Expected: all pass.
- [ ] **Step 5: Commit** `feat(desk): add a board from its file, and use a changed one`.

---

### Task 13: Beside a script, closing, and boards in the demo

**Files:**
- Modify: `src/metrideck/desk/io_page.py`, `window.py` (`_outputs_settled`), `busy_popup.py`, `demo.py`, `demo_script.py`
- Test: `tests/desk/test_io_beside_a_script.py`, `tests/desk/test_output_closing.py`, `tests/desk/test_demo_workflow.py`

**Interfaces:**
- Consumes: `Busy` (Task 6), the nine closing methods (Task 4), `StoppedBar`
- Produces: the nine closing methods on `IoPage`; in the demo `SIMULATED_FIXTURE = InstrumentConfig("fixture", "demo-fixture", "COM12")` (text) and `SIMULATED_RELAYS = InstrumentConfig("relays", "demo-relays", "COM13")` (Modbus), with their files in the demo's profile folder

- [ ] **Step 1: Write the failing tests.** In words:
  - A script controls the board: setting an output, also to its safe value, a command and a check bring up the popup with the script's name; **All safe** does not and locks the board, as `io_all_safe` does today; reading goes on. Wait, stop and "Allow again" as in Task 6.
  - The script takes the board between press and release: the popup, nothing sent. A Safe State comes in between: nothing sent, and the row says why.
  - Closing with `dut_power` on by this window, or left on by a program that has ended: `fixture: dut_power is on` in the question. Controlled by a running script: not asked about, and still on afterwards.
  - **Yes:** the supply is off before the relay opens, then the window closes. The board does not answer: the window stays and says what may still be on. **No:** the relay stays on after the window has closed. **Cancel:** the window goes on as before.
  - An output that cannot report itself is asked about once more after it was told its safe value, as for supplies.
  - A supply and a board, and the service is gone: the window says that it could not look, and can be closed.
  - In the demo both boards work through the tab; the demo script also switches `dut_power`, and stopping it switches the supply off first.
- [ ] **Step 2: Run them.** Expected: fail.
- [ ] **Step 3: Implement it.** `_outputs_settled` asks both pages at once, puts one question, and lets the boards go safe when `supplies_page.switching_outputs_off()` is False.
- [ ] **Step 4: Run the whole suite,** then look at the demo as in Task 8, with one board, with a file of fifty channels and with long names.
- [ ] **Step 5: Commit** `feat(desk): boards beside scripts, and when the window closes`.

---

## Step 4 of the design: the terminal

### Task 14: A typed line

**Files:**
- Create: `src/metrideck/auxio/typed.py`
- Modify: `src/metrideck/auxio/textlink.py`, `talk.py`, `output.py`, `controller.py`, `client.py`, `src/metrideck/service/boards.py`
- Test: `tests/auxio/test_typed_lines.py`; `test_fault_list.py`, `any_board.py`, `test_any_board.py`, `test_programs_and_faults.py` extended

**Interfaces:**
- Consumes: the controller's way of changing an output: the note on disk first, control, a sign of life, the last check before sending
- Produces:
  - `TextLink.say(line: str, last_moment: Callable[[], None]) -> list[str]`: sends it once, gives back every line that arrives within `reply_timeout_ms`, looks at `hurry` every 50 ms, and leaves the link out of step, so that the next exchange asks `identify` first
  - `Typed(controller)`, as `IoController.typed`, with `line(session: str, text: str, *, decided_at: float) -> list[str]`
  - `OutputState.may_be_anything(by: Session) -> None`
  - Request `io_line {text, decided_at}` (for `kind="gui"` only; view in the header, the lines in the payload) and `IoClient.type_line(text: str) -> list[str]`

- [ ] **Step 1: Write the failing tests**

```python
def test_a_typed_line_is_a_change_and_the_board_is_read_again():
    rig = Rig()
    s = rig.session("window")
    assert rig.io.typed.line(s, "K1 1", decided_at=rig.clock.now) == ["OK"]
    k1 = next(o for o in rig.io.view().outputs if o.channel == "dut_power")
    assert (k1.state, k1.value, k1.responsible) == ("away", "on", "window")
    assert set(rig.saved[-1][0][0]["outputs"]) >= {"dut_power"}
    rig.io.end_session(s, clean=False)                  # the window crashes
    rig.pass_time(3)
    assert rig.board.outputs == {"dut_power": "off", "fan": 100.0}


def test_the_answer_to_a_typed_line_is_never_taken_for_the_state():
    rig = Rig()
    s = rig.session("window")
    rig.io.all_safe(s)
    rig.board.faults["STATUS?"] = "wrong_reply"         # it answers the typed line with K1=1, although K1 is off
    before = len(rig.board.received)
    rig.io.typed.line(s, "STATUS?", decided_at=rig.clock.now)
    since = rig.board.received[before:]
    assert "ID?" in since and since.count("STATUS?") >= 3           # the typed one, and two of its own
    assert {(o.channel, o.state, o.value) for o in rig.io.view().outputs} == {
        ("dut_power", "safe", "off"), ("fan", "safe", 100.0)}
```

  In words, one test each:
  - An answer to a routine question that comes in after the line has been sent is not taken for the state after it.
  - The note with every output is on disk before the line is sent; a full disk: nothing is sent.
  - `VERSION?`: outputs that were safe and say so twice are safe again, and the window can let go.
  - `K1 0` typed while `dut_power` is on: MetriDeck sends the safe value once itself, then it counts as safe.
  - An output that cannot report itself is `unknown` until **All safe**.
  - Locked by a Safe State, controlled by a script, or decided before a Safe State: refused, and nothing is sent. No `kind="gui"`: refused with `lines are typed in the MetriDeck window only`.
  - A Safe State 0.1 s after the line, with a board that does not answer and `reply_timeout_ms` 500: its first command is sent within 0.1 s. Signs of life are sent on time during ten lines in a row.
  - Empty, two lines in one, 1,001 characters, a character that cannot be sent: refused with the reason. 1,000 characters are sent.
  - The line is never sent twice, whatever fault follows. It is in the service's log with the name of the program.
  - Messages of the line have the cause `typed`.
- [ ] **Step 2: Run them.** `python -m pytest tests/auxio/test_typed_lines.py -q`. Expected: `IoController` has no `typed`.
- [ ] **Step 3: Implement it.** At the last moment before sending, every output becomes away, by this session, not yet told to it, with nothing expected; "was told its safe value" is kept only for outputs that were safe. Afterwards: ask who it is, read until two answers agree, and take what they say as what was asked for. An output that was away and now reads its safe value is told it once more.
- [ ] **Step 4: Add typed lines to the fault tests.** In `test_fault_list.py` a typed line at every message of the list with every fault of `FAULTS`; in the random boards and programs one step in eight is a typed line: a command of the file, a question, nonsense. The rule stays: whatever fails, every described output ends safe, or MetriDeck says that it may not have.
- [ ] **Step 5: Run them long once:** 50,000 random boards (at most 15 workers), then the whole suite. Expected: no failure. Correct what it finds, with a test of its own.
- [ ] **Step 6: Commit** `feat(auxio): a line typed in the window, under the safety rules`.

---

### Task 15: Raw registers

**Files:**
- Create: `src/metrideck/auxio/registers.py`
- Modify: `src/metrideck/auxio/modbus.py`, `talk.py`, `typed.py`, `client.py`, `src/metrideck/service/boards.py`
- Test: `tests/auxio/test_raw_registers.py`; the fault tests of Task 14 extended

**Interfaces:**
- Consumes: `Address.pack`, `Address.unpack`, `_ask` with its pacing, `Typed`
- Produces:
  - `Table = Literal["coil", "discrete_input", "register", "input_register"]` (the names of the description file), in `registers.py`, with `to_words(value: str, type: str, word_order: str) -> list[int]`, `from_words(words: list[int], type: str, word_order: str) -> float`, `manual_number(table: Table, address: int) -> str`, `in_the_file(profile: IoProfile, device: int, table: Table, address: int, words: list[int]) -> str`
  - `ModbusLink.read_raw(device: int, table: Table, address: int, count: int) -> list[int]` and `write_raw(device: int, table: Table, address: int, words: list[int], last_moment: Callable[[], None]) -> None`
  - `Typed.registers(session, device, table, address, count) -> list[int]` and `Typed.write_register(session, device, table, address, words, *, decided_at) -> None`
  - Requests `io_registers` and `io_write_register`; `IoClient.registers(...)` and `IoClient.write_register(...)` with the same parameters

- [ ] **Step 1: Write the failing tests**

```python
@pytest.mark.parametrize("table, address, number", [
    ("coil", 0, "1"), ("discrete_input", 0, "10001"), ("input_register", 1, "30002"), ("register", 4, "40005"),
    ("register", 9998, "49999"), ("register", 9999, "410000"), ("register", 65535, "465536")])
def test_the_number_a_manual_uses(table, address, number):
    assert manual_number(table, address) == number


def test_the_last_column_says_what_the_file_makes_of_it():
    p = profile(MODBUS)
    assert in_the_file(p, 1, "register", 4, [400]) == "heater = 40 %"
    assert in_the_file(p, 1, "register", 5, [0]) == in_the_file(p, 7, "register", 4, [400]) == "not listed"
```

  In words, one test each:
  - Reading works beside a script, while locked, and without control; it changes no note and no output.
  - Coils 0 to 9 come back as ten zeros and ones; 125 registers and 2,000 coils in one question; 126, 2,001, device 0, device 248 and address 65,536 are refused before anything is sent.
  - Device 7, which is not in the file, does not answer: the error says so, the board keeps its contact, no error count of a listed module rises, and the next routine question goes out on time.
  - Device 7 does answer: its late answer is never taken for one of device 1.
  - Writing `heater` (register 4) counts as a change of every output, as a typed line does. An answer to a question from before the write is not taken for the state after it.
  - One coil uses function 5, one register 6, a `float32` 16. A device that refuses gives its reason in words.
  - `min_poll_ms: 400` keeps its distance between raw and routine questions, too.
  - Ten questions in a row, 500 ms each without an answer: a Safe State in between starts after the one that is under way.
  - `to_words("-1", "int16", ...)`, `"3.5"` as `uint16` (refused), `70000` as `uint16` (refused), `1.5` as `float32` in both word orders.
- [ ] **Step 2: Run them.** Expected: no module.
- [ ] **Step 3: Implement it.** An unknown device gets a `Module` and an `_Owed` of its own that `modules` does not list. A written place that belongs to an output counts for `_set_since`.
- [ ] **Step 4: Add raw writes to the fault tests** as in Task 14, run 50,000 random boards once, then the whole suite. Expected: no failure.
- [ ] **Step 5: Commit** `feat(auxio): read and write registers by number`.

---

### Task 16: The terminal in the window

**Files:**
- Create: `src/metrideck/desk/io_terminal.py`
- Modify: `src/metrideck/desk/io_page.py`, `io_worker.py`, `io_panel.py`
- Test: `tests/desk/test_io_terminal.py`

**Interfaces:**
- Consumes: `Watched.messages`, `missed`; `IoClient.type_line`, `registers`, `write_register`; `registers.py`
- Produces: `Terminal(profile: IoProfile | None)`: `add(messages: Sequence[Message], missed: int)`, `text() -> str`, `clear()`; signals `line(str)`, `read(int, str, int, int)` (device, table, address, count), `write(int, str, int, object)` (…, words); `BoardWorker.type_line(text)`, `read_registers(...)`, `write_register(...)`, each answered by `done`

- [ ] **Step 1: Write the failing tests**

```python
def test_lines_as_the_design_shows_them(terminal):
    at = datetime(2026, 12, 26, 12, 4, 40, 880_000).timestamp()
    terminal.add([Message(1, at, ">", "VERSION?", "typed"), Message(2, at + 0.017, "?", "v1.3 Dec 20", "typed"),
                  Message(3, at + 0.1, ">", "STATUS?", "routine")], 0)
    first, second = terminal.text().splitlines()            # the routine one is hidden at the start
    assert first.split() == ["12:04:40.880", ">", "VERSION?", "typed"]
    assert second.startswith("12:04:40.897 ? v1.3 Dec 20") and second.endswith("not in the file")
```

  In words, one test each:
  - **Hide routine polling** off: all three. `?` and `!` and messages of the connection are never hidden.
  - 300 messages in one answer, twenty times: the window handles a click in between within 100 ms, 2,000 stay. `missed=1400` gives the line `1,400 messages were left out here`. Scrolled up, the view stays where it is; at the end it follows.
  - Enter and **Send** send once; the field is empty afterwards; arrow up and down bring back earlier lines. A refused line stays in the field with the reason below.
  - A script has the board: the popup, and the line stays in the field.
  - The sentence `The limits of the file do not hold for what you type here, and nothing makes safe what the file does not describe.` is always in sight.
  - **Copy**, **Save…** (what is shown, UTF-8) and **Clear** (only this view: another window still has them).
  - Modbus: fields as in the design with device, kind, address, count, type; the table with address, number of the manual, hex, value and "In the file"; types and word order as in the file; **Write** only for coils and holding registers; count 200 for registers is refused at the field; a missing answer stands in the messages in plain words.
  - At 1280×800 with fifty channels the controls and the terminal both have at least 480 px, and the line to type is in sight.
- [ ] **Step 2: Run them.** Expected: no module.
- [ ] **Step 3: Implement it.** The controls and the terminal stand side by side in a `QSplitter`. The worker asks with `after`, the number of the last message; a new `incarnation` in the view starts again at 0.
- [ ] **Step 4: Run the whole suite.** Expected: all pass. Look at both kinds in the demo.
- [ ] **Step 5: Commit** `feat(desk): a terminal beside the controls of a board`.

---

### Task 17: The terminal without a description

**Files:**
- Create: `src/metrideck/service/bare_port.py`, `src/metrideck/desk/io_port.py`
- Modify: `src/metrideck/service/server.py`, `boards.py`, `src/metrideck/auxio/controller.py` (`lend`, `take_back`), `src/metrideck/desk/io_page.py`
- Test: `tests/service/test_bare_port.py`, `tests/desk/test_io_port.py`

**Interfaces:**
- Consumes: `open_stream`, `ModbusLink`, `Messages`, `Terminal`, `on_record()`
- Produces:
  - `PortSettings(kind: Literal["text", "modbus"], endpoint: str, baudrate: int = 9600, parity: str = "none", stopbits: float = 1, dtr: bool | None = None, end_of_line: str = "\n")`, frozen, in `bare_port.py`
  - Requests of a connection without an instrument, for `kind="gui"` only: `port_open {settings, instrument?}`, `port_send {line}`, `port_watch {after}`, `port_registers`, `port_write_register`, `port_close`. The port belongs to the connection and is closed with it
  - `BarePortClient(settings, instrument=None)`: `send(line)`, `watch(after) -> tuple[list[Message], int]`, `registers(...)`, `write_register(...)`, `close()`
  - `IoController.lend(by: str) -> None`, `take_back() -> None`
  - `OpenPortDialog`, and `PortTerminal(client)` with the yellow bar

- [ ] **Step 1: Write the failing tests** with `TcpBoard`. In words:
  - Text: every byte appears within 0.2 s, also half a line; bytes that are no text as `\x00`; a line ends with the chosen end. Modbus: registers can be read and written, with no question of its own.
  - Refused, with the name: the port is open for another program; it belongs to the instrument `fluke123`; it belongs to a board (`use Terminal only there`); COM7 and `com7` are one port.
  - **Terminal only** for a registered board that answers something else than its `identify`: MetriDeck asks nothing meanwhile, a script that opens the board hears `the MetriDeck window has its port open as a terminal`. Refused while something of it is on record as away: `MetriDeck needs the port to make dut_power safe`, and while a program uses it.
  - After a line was sent that way every output is on record. Back to normal: once the board says who it is, every output is made safe before anything else. The service dies in between: the same after its restart.
  - The window crashes: the port is closed and the board is MetriDeck's again. A bench-wide Safe State while the terminal is open: the port is taken back, the board is made safe if it can be, otherwise it is named as `failed`.
  - The bar says `Terminal only: MetriDeck does not know what is switched on here, and makes nothing safe.`
  - The dialog offers the ports that no instrument has, remembers the last settings, and shows a refusal in its own window.
- [ ] **Step 2: Run them.** Expected: no module.
- [ ] **Step 3: Implement it.** Text: a thread that reads the raw stream into `Messages`. Modbus: `ModbusLink` on a small description made up for it, opened without asking anything.
- [ ] **Step 4: Run the whole suite.** Expected: all pass. `controller.py` is still below 900 lines.
- [ ] **Step 5: Commit** `feat(desk): a terminal for boards without a working description`.

---

## Step 5 of the design: the Log

### Task 18: Boards in the Log

**Files:**
- Modify: `src/metrideck/auxio/profile.py` (`to_model_description`, `places`), `src/metrideck/datalog/sources.py`, `definition.py`, `src/metrideck/desk/log_worker.py` (`_connector`), `log_tab.py`, the connectors of `metrideck log`
- Test: `tests/datalog/test_io_source.py`, `tests/datalog/test_definition.py`, `tests/datalog/test_cli_log.py`, `tests/desk/test_log_tab.py`

**Interfaces:**
- Consumes: the `Source` protocol; `IoClient.view()`; the CSV header `column [unit]`
- Produces: `IoProfile.places(channel: str) -> dict[str, int]` (empty for a number); `IoSource(client: IoClient, id: str)`; `TriggerRule` with `op="is"` and `value: str | None = None`; `LogDefinition.with_places(places: Mapping[ReadingRef, Mapping[str, int]]) -> LogDefinition`, which fills in `threshold` for "is"

- [ ] **Step 1: Write the failing tests**

```python
def test_is_for_named_values_on_the_command_line():
    rule = TriggerRule.parse("fixture:lid is open:bookmark")
    assert (str(rule.reading), rule.op, rule.value, rule.action) == ("fixture:lid", "is", "open", "bookmark")
    assert rule.describe() == "fixture:lid is open" and TriggerRule.from_json(rule.to_json()) == rule
    assert not rule.matches(1.0)                                    # not before its place in the file is known


def test_named_values_are_numbers_and_the_column_says_so(io):
    source = IoSource(io.client(), "fixture")
    assert source.units(["t_board", "lid", "dut_power"]) == {
        "t_board": "degC", "lid": "closed=0 open=1", "dut_power": "off=0 on=1"}
    io.board.set_input("lid", "open")
    wait_until(lambda: source.read(["lid"])["lid"] == (1.0, None), timeout=5)
```

  In words, one test each:
  - A log of `fixture:t_board` and `fixture:lid` has the columns `fixture.t_board [degC]` and `fixture.lid [closed=0 open=1]`. A file that lists `on` before `off` gives `on` the 0.
  - `fault: open` leaves the cell empty with the reason in the journal. So does lost contact; the log goes on, and the values come back with the contact.
  - Twenty rows a second send the board nothing more than without a log. Values are the last ones known.
  - A log runs beside a script that controls the board and beside the I/O tab, and takes no control.
  - `fixture:lid is ajar` is refused before the log starts, with `closed, open`; `fixture:lid > 0.5` is refused with `use "is"`; `t_board is 20` with `use >, < or outside`.
  - A trigger "is" bookmarks the row in which the value appears, and starts a capture on the oscilloscope. A preset with it can be saved and loaded; presets from before still load.
  - The Log tab lists a board's channels, offers **is** with the names of the file, and says `fixture is asked once a second (poll_s in its file): faster rows repeat its last value.` if the interval is shorter.
  - The watch deck and All instruments do not offer boards because of this.
- [ ] **Step 2: Run them.** Expected: fail (`cannot be logged yet`).
- [ ] **Step 3: Implement it.** Both ways to start a log resolve the names with `with_places` after they have opened the board, from the description in force in the service.
- [ ] **Step 4: Run the whole suite.** Expected: all pass.
- [ ] **Step 5: Commit** `feat(log): the channels of I/O boards`.

---

## Step 6 of the design: documents

### Task 19: Guide, help and the last look

**Files:**
- Modify: `docs/guides/bench-io.md`, `cli-and-python-api.md`, `logging-storage-and-importers.md`, `troubleshooting-and-service.md`, `docs/adr/001-meter-workspace.md`, `docs/design-system.md`, `docs/known-issues.md`, `docs/planned-features.md`, `docs/metrideck-strategic-roadmap.md`, `src/metrideck/desk/help.html`, `README.md`, `tools/desk_screenshots.py`, `tools/io_boards/README.md`
- Test: `tests/desk/test_help_text.py`, `tests/desk/test_looks.py`, `tests/auxio/test_guide.py`

- [ ] **Step 1: Write the failing tests.** In words: the built-in help has a section for each new tab and names every button of both by its exact text; `test_looks.py` opens the window at 1280×800 in dark and light with one board, with fifty channels and with long names, and finds no label cut off, no scroll bar across, and the Safe State button in sight on all eight tabs.
- [ ] **Step 2: Write the documents.** The guide gets "In the desktop": connecting (an Arduino restarts), who has the board, the terminal and what it cannot protect, a board that does not say who it is, check, a changed file. Troubleshooting: the popup, a stopped script, that the older questions of the window hold up the Safe State button while they are open, and `metrideck safe`. **Override** and **Ask to release** are described for scopes and meters only. ADR 001 gets a note on the two new tabs. The roadmap and planned features say what is done, what is not in this version, and that the release waits for a real board.
- [ ] **Step 3: Take the pictures** of both tabs with the demo and put them into the guide.
- [ ] **Step 4: Run everything once more:** the whole suite; the tests that CI runs on their own, with 3,000 random stops of programs and 200,000 random boards; the suite on Linux; the demo by hand, from start to close.
- [ ] **Step 5: Commit** `docs: the new tabs in guide, help and roadmap`.
- [ ] **Step 6: One review of the whole branch** as the chosen way of working has it. Correct what is confirmed, each with a test first.
- [ ] **Step 7: Tell the owner** what is done and how to check the Arduino Mega with **Check board…**. Ask before pushing, opening a pull request or merging. **No release before a real board has passed.**
