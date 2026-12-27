# I/O boards, supplies and loads in the desktop: design

Date: 2026-12-26. Status: **approved by the owner on 2026-12-26, and built the same day** by this
[plan](../plans/2026-12-26-desktop-io-and-supplies.md); not released yet. Roadmap: Phase 3B, [P3.5], `v0.5.0`. It continues [auxiliary I/O and its controller](2026-12-23-aux-io-controller-design.md), whose steps 1 to 3 are
in `main`, and replaces what that document says about the desktop.

## In short

The desktop gets two new tabs. **I/O** shows one board at a time: switches, input fields, readouts and buttons on the left,
and beside them a terminal that shows every message and lets you send your own. For a Modbus module the terminal reads and
writes registers. **Supplies & Loads** shows all power supplies and electronic loads on one page, with their controls and
readouts.

If a script is using what you want to change, a popup asks whether to wait or to stop the script. One **Safe State**
button for the whole bench is always in sight. The channels of a board can be recorded in the **Log**.

## Intent

**Why:** checking a new setup and finding faults in it. The owner wants "convenient and easy to read device interaction",
without writing a script first.

**Decided by the owner (2026-12-26)**

1. The I/O tab has simple input fields, meters for values and toggles for each board, buttons for the other commands
   that are defined, and a simple terminal and/or Modbus register read and write.
2. The tab for supplies and loads has controls and readouts.
3. Whoever wants to change a board or supply that a running script is using gets a popup: wait, or stop the script.
4. The I/O tab shows one board at a time, with the terminal beside its controls.
5. The terminal goes through the MetriDeck service, not directly to the port.
6. `v0.5.0` is not released before at least one real board has been checked.

Proposed together with 4 and 5, and not objected to: how "wait" and "stop" work, that switching off never asks, when the
window lets go of a board, the "Check board" button, and a terminal for boards without a working description file. The rest
is a proposal. [Calls to check](#calls-to-check) lists what goes beyond that.

**What has changed since the first design.** It said: no text that is not in the file, because MetriDeck would no longer
know what is switched on. The terminal needs exactly that. The rule is replaced by another one: after each line a person
types, MetriDeck treats every output as unknown and reads it again (see [Terminal](#terminal)). For scripts the old rule
stays: there is no typed line in Python, `pytest` or the CLI.

## Goals

1. Wire a board, open the tab, and see within seconds whether it answers, what it says and what it does.
2. When something does not work, see the reason on the same page: the messages, the error in plain words, what a switch
   really sends.
3. Change any output of any supply, load or board by hand, without leaving it on by accident.
4. The desktop never gets around a safety rule that holds for scripts. What the terminal cannot protect, it says.
5. Everything can be tried in the demo, without hardware.

## Not in this version

- Editing a description file inside MetriDeck. **Edit file** opens it in the program that Windows or Linux uses for it.
- Curves of supplies and boards in the new tabs: that is what the **Log** and the watch deck in **Meters** are for.
- Reading a register over and over from the terminal, scanning for devices, macros, sending files.
- Typed commands for supplies and loads.
- Killing the process of a script.
- Automatic reactions such as "off above 80 °C" (guards, Phase 4).
- Settings for a single board (`--option`): they stay on the command line.

## Approaches

**Layout of the I/O tab.** *One board at a time* puts the terminal beside the controls, so one sees what a switch really
sends; other boards are only a dot. *All boards on one page* gives a better overview, but the terminal moves to a window of
its own. The owner chose the first: troubleshooting is about one board.

**Way to the board.** *Through the service* keeps switches, readouts and Safe State working while you type, and only one
program ever has the port. It costs more: the controller has to learn what a typed line means. *Directly on the port* is
simpler, but MetriDeck has to let go of the board, and nothing protects its outputs meanwhile. The owner chose the first.

**Stopping a script.** *Taking its instruments away* lets `pytest` or Jupyter save their results; the script fails at its
next command. *Killing the process* is quicker to explain, but loses unsaved data and may take a whole notebook with it.
Proposed and not objected to: the first.

## The window

```text
Waveforms | Meters | Supplies & Loads | I/O | Log | Analyse | Report | Library          [ Safe State ]
```

- **Safe State** sits at the right end of the tab bar, so it is in sight on every tab. (In the mockup it was inside both new
  tabs.) It is there as soon as the instrument list has a supply, a load or a board.
- One click, no question. It does what `metrideck safe` does: supplies, loads and fans at once, everything else after them,
  2 s later at most. It works at any time, whatever else the window is doing.
- Then a window lists one result for each output, what may still be on first. Everything is locked. Each instrument has
  **Enable again** there and on its own card; there is no button that enables all of them at once.
- Supply and load panels move out of **Meters**. No panel is in two tabs ([ADR 001](../../adr/001-meter-workspace.md)).
  Tiles in the watch deck of **Meters** may still show their readings; a click on such a tile opens the new tab. A supply
  or board chosen anywhere else in the desktop opens its tab, too.

- Both new tabs look like the others (the owner, 2026-12-26, after seeing the first one): the strip of instruments with
  status dots from **Waveforms**, titled cards, channel colours, the same background and margins.
  [Design system 4.7](../../design-system.md) has the details.

## I/O tab

```text
(● fixture)  (● relays)  (○ pi-probe)  [+ Add board…]  [Open a port…]
Bench fixture (Mega)   COM7 · connected · goes safe by itself after 2 s   [Check board…] [All safe] [Disconnect] [⋯]
+- Outputs ------------------------------------+- Terminal ------------------ [x] hide routine polling -+
| dut_power  [OFF|ON]              ON          | 12:04:31.204 > K1 1                                    |
| fan        [ 40 ] % [Set]        40 %  ===-- | 12:04:31.219 < OK                                      |
+- Inputs -------------------------------------+ 12:04:40.880 > VERSION?            typed               |
| t_board    24.6 °C    ==-----  -40 to 150    | 12:04:40.897 ? v1.3 Dec 20         not in the file     |
| lid        closed                            |                                                        |
+- Commands -----------------------------------+                                                        |
| move   steps [ 200 ] [Run]                   | [ VERSION?                                  ] [ Send ]  |
+----------------------------------------------+--------------------------------------------------------+
Last error 12:01:07: fan = 140: the board said: out of range                              [All errors…]
```

### Connecting

- Choosing a board connects to it. It stays connected while the tab is open. **An Arduino usually restarts when it is
  connected**, as with every other command.
- Leaving the tab ends the connection after 30 s, as for a script that has ended, unless an output is away from its safe
  value: then the window keeps it.
- **Disconnect** lets go of the port at once, so that new firmware can be uploaded. While something is away from its safe
  value, or another program uses the board, it says so and does nothing. The window stays disconnected until **Connect**.
- The dot: grey is not connected, green is in order, amber is locked by a Safe State or needs a look, red is no contact or
  a description file that cannot be used. The header always says the same in words.

### Outputs, inputs and commands

- **Named values** are buttons side by side, one for each value (a list from five on). **A number** has a field, its unit
  and **Set** (or Enter); nothing is sent while typing. Limits are those of the file.
- Every button names the value it sets. There is no "toggle", which would do the opposite if the screen is a moment old.
- What is shown large is **what the board says**, not what was sent. An output that cannot report itself says "told ON,
  cannot report itself". What nobody can say is **UNKNOWN**. An output away from its safe value is marked.
- A number with `min` and `max` has a bar. A fault is a word in red, never a number.
- If a change fails, the reason stands under that row until the next change.
- **Commands** are the `actions` of the file: a field for each parameter, **Run**, and the values from the reply beside it.
- **All safe** sets every output to its safe value, without a lock. If a script controls the board it is a Safe State of
  this board, with the lock, as `io_all_safe` is today.

### Who has the board

One program controls a whole board. The window is a program like any other:

- It takes control with the first change, a typed line, or a check, and **lets go once every output is at its safe value**.
  A board without outputs is let go at once.
- Until then a script can read the board, but not change it. Its error says: `fixture is controlled by the MetriDeck
  window (dut_power is on). Set it to its safe value there, or close the window.`
- If the window crashes meanwhile, everything is made safe, as after a script that crashed.

### Terminal

**For text boards** it shows each line with the time, `>` sent, `<` understood, `?` fits nothing in the file. **Hide routine
polling** (on at the start) leaves out the questions MetriDeck asks by itself, and their answers. What fits nothing in the
file is never hidden. The service keeps the last 2,000 messages of each board in memory, so what a script did before the
tab was opened can be seen, too. **Copy**, **Save…** and **Clear**; the arrow keys bring back earlier lines.

**For Modbus** there are fields instead of a line, and the messages below them in hex, each with what it is about:

```text
Device [1]  [Holding register v]  Address [4]  Count [2]  [uint16 v]  [Read]     Value [400]  [Write]
Address   Manual no.   Hex    Value   In the file
4         40005        0190   400     heater = 40.0 %
5         40006        0000   0       not listed
```

- Kinds: coil, discrete input, holding register, input register. Types and word order as in the file. Values are raw,
  without `scale` and `offset`; the last column shows what the file makes of them. Device ids that are not in the file can be
  asked, too; silence from such a device is no loss of contact.
- Up to 125 registers or 2,000 coils in one question, which is what Modbus allows. No broadcast (device 0): nobody would
  answer.
- `min_poll_ms` and `pacing_ms` hold here, too. Every refusal and every missing answer is logged in plain words.

**What a typed line or a written register means**

1. It is a change. It needs control of the board, and is refused while a Safe State locks it. Reading registers is not a
   change: it is always possible, also beside a script.
2. Before it is sent, it is on record (on disk) that every output may be away from its safe value.
3. After it, whatever arrives within `reply_timeout_ms` is shown. Then the board is asked who it is, so that no late answer
   is taken for another one, and **every output is read again**.
4. An output that was safe before, and says so twice, is safe. Any other value counts as set by this window: it goes safe
   when the window crashes, and on **All safe**. An output that cannot report itself is UNKNOWN until it is made safe.
5. **Limits of the file do not apply to it, and what it switches on that the file does not describe is made safe by
   nothing.** The terminal always shows that sentence.

One line at a time, at most 1,000 characters. The end of the line comes from the file. A typed line is never sent twice, and
it is in the service's log together with who typed it.

**Nothing typed holds up what keeps the board safe.** A Safe State goes first, also while the answer to a typed line is still
awaited, and signs of life go out on time. This holds for reading registers, too, which is done one question at a time.

### Terminal without a working description

Two cases in which the board cannot be used otherwise, and a terminal is needed most:

- **A registered board that does not say who it is** (wrong speed, wrong firmware, swapped port). Its messages can be seen
  in any case, because MetriDeck keeps asking. **Terminal only** in the header lets you send, too.
- **Open a port…**: no file at all. You choose text or Modbus, port or address, speed, parity, stop bits, end of line, DTR.

Such a terminal shows everything that arrives, also half a line and bytes that are no text (`\x00`), because these are the
signs of a wrong speed. A yellow bar says: `Terminal only: MetriDeck does not know what is switched on here, and makes
nothing safe.` The service opens the port, so no script can get it meanwhile, and is told why. It is refused

- if a program uses that port, or it belongs to an instrument that is not a board;
- if MetriDeck has an output of that board on record as possibly on: it then needs the port to make it safe. The messages can
  still be watched.

What you send to a registered board this way is on record, too: once the board says who it is again, every output is made safe
before anything else. With **Open a port…** there is no description, and so nothing MetriDeck could do.

### Check board, file, adding

- **Check board…** does what `metrideck io check` does, with the same code: you tick the outputs that may be switched now,
  each with a value, and see each step: set, read back, silence, has the board gone safe by itself. At the end everything is
  made safe. **Copy result** gives the text for the table in the [guide](../../guides/bench-io.md#checked-on-the-bench).
  This is the check on a real board that `v0.5.0` waits for.
- **Edit file** (under ⋯) opens the description file. When it has changed, the header says so. **Use the new file** checks it
  first: a mistake is shown with its reason, and nothing changes until it is corrected. Then the window connects anew with it.
  As today, that needs every output at its safe value and no other program that uses the board.
- **+ Add board…** is the dialog for instruments, which already lists the boards whose files are in the profile folder. New:
  **From a file…** checks a description file and copies it into that folder (it asks before it replaces one), and a field
  for the name, needed for two boards of one type. The board can be used at once, without restarting the service.

## Supplies & Loads tab

```text
+- Siglent SPD3303X-E   192.168.1.50 ----------------------------- [All outputs OFF (Safe State)] -+
| CH1  ON    [OFF|ON]   5.001 V   0.412 A   2.06 W        set [ 5.000 V] [ 0.500 A] [Apply]          |
| CH2  OFF   [OFF|ON]   0.000 V   0.000 A   0.00 W        set [12.000 V] [ 1.000 A] [Apply]          |
+- Siglent SDL1020X-E   192.168.1.51 ----------------------------- [Input OFF (Safe State)] -------+
| Load OFF   [OFF|ON]   4.998 V   0.000 A   0.00 W        [CC v] [ 0.400 A] [Apply]                 |
+----------------------------------------------------------------------------------------------------+
```

- All of them on one page, one row for each output, in the order of the instrument list. The page scrolls if needed.
- **What the controls do does not change.** The rules since `v0.4.0` stay: ON only at the settings the boxes show, a click
  counts for what was shown when the button went down, OFF at any time, "Confirm OFF" for outputs that cannot report
  themselves, the lock after a Safe State. Only the arrangement is new.
- The readouts refresh once a second while the tab is open. The supply is only read for that.
- A supply or load that does not answer keeps its card, with UNKNOWN and the reason.

## When a script has it

### The popup

It comes when you want to change something that another program controls: ON or Apply of a supply or load, an output, a
command, a typed line, a check. **Never** for OFF, a Safe State, **All safe**, or reading. Setting a single output of a board
to its safe value does bring it up, because one program controls the whole board. There is no popup either for what a program
left on that has ended: nobody controls it, so you can change it at once.

```text
ripple_test.py is using fixture
It also controls the supply spd3303x. Your change to dut_power was not sent.
Stopping it switches its supplies and loads off first, then puts its boards at their safe values.
The script ends with an error.
[ Wait until it is done ]  [ Stop the script ]                                            [ Cancel ]
```

So that it can name the script, a program is called by its file name (`ripple_test.py`, `pytest`, `Jupyter`) unless it
gives another one. Today a script that uses a supply, a load or a board is just "python".

**Wait.** The popup closes, and the card says `Waiting for ripple_test.py` with **Stop the script** and **Do not wait**.
When the instrument has been free for a second, card and status bar say so, and you click again. The first click is not
sent then: the script may have left things in another state. If another script takes it first, the card goes on waiting.

**Stop.** The service takes everything away from that program (from its process, whatever number of connections it has):

1. From that moment none of its commands is carried out any more, except OFF and Safe State.
2. All supplies and loads it has switched on go off, then its boards go safe, 2 s later at most: exactly what happens when a
   script crashes. This also holds for a script that was opened with `keep_outputs_on`.
3. The popup shows one result for each output. What may still be on stands first, and the service keeps trying.
4. The script gets an error at its next command: `stopped from the MetriDeck window at 12:04:40`.
5. **It stays stopped.** Otherwise the next test of a `pytest` run would simply take the supply again. The tabs show
   `ripple_test.py is stopped` with **Allow again**, for a notebook whose process goes on. It is over when the process ends,
   or the service restarts.

If the program in control has changed since the popup came up, nothing is stopped, and the popup asks again.

What this cannot do: a script that is in the middle of a calculation goes on until its next command to an instrument. A
script that uses a second process for its instruments is known by that one. Scopes and meters are not taken away from it.

The buttons **Ask to release** and **Override** in the status bar no longer apply to supplies and loads. For scopes and
meters they stay.

### Closing the window

As today for supplies and loads, and now for boards, too: the window looks at everything again and asks about what is still
on. For a board that is every output that this window, or a program that has ended, has left away from its safe value. What
a running script controls is the script's business and is not asked about.

**Yes** switches supplies and loads off first, then makes the boards safe, and closes once that is confirmed. **No** closes
and leaves everything as it is. **Cancel** keeps the window open.

## Boards in the Log

- Every output and input of a board is a reading: `fixture:t_board`. In the Log tab and with `metrideck log`.
- **Numbers** are logged with their unit. **Named values** as the number of their place in the file, counted from 0, and
  the column says so: `fixture.lid [closed=0 open=1]`. So a relay can be drawn as a curve. It is the order in the file that
  counts, not what is sent to the board: if `off` is listed first it is 0, also for a relay that switches on with a 0.
- A fault leaves the cell empty, with the reason in the journal, as for other instruments.
- A row takes what the board said last, `poll_s` old at most (1 s by default). The log asks nothing by itself, because with a
  slow module that could take seconds. For faster rows, `poll_s` in the file has to be shorter; the Log tab says so if the
  interval is shorter than `poll_s`.
- **Triggers:** `>`, `<` and `outside` for numbers, and new: **is** for named values, also on the command line
  (`--trigger "fixture:lid is open:bookmark"`). A trigger can bookmark a row or start a capture on a scope, as today. It never switches an output.
- The log only reads. It runs beside a script, and beside you in the I/O tab. If contact with the board is lost, the log goes
  on with empty cells.

## Demo

The demo gets a simulated supply (SPD3303X), a load (SDL1020X), a text board and a Modbus module, each used through the real
tabs. A **Demo script** button in the demo bar starts a small script that switches the supply and the board, so that wait and
stop can be tried. All description files of the demo are in its own folder.

## How it is built

**Service**

| Part | What is new |
| --- | --- |
| `auxio/controller.py`, `auxio/textlink.py`, `auxio/modbus.py` | A typed line; reading and writing raw registers; the last 2,000 messages, each with what caused it (routine, command, typed); listeners hear when contact, control, the lock or the state of an output changes, not at each new reading |
| `service/boards.py` | `io_watch`: the view and the messages since the last question, in one answer. The window asks five times a second for the one board it shows. `io_line`, `io_registers`, `io_write_register`, `io_let_go` (Disconnect) |
| `service/stopped.py` (new) | Stopping a program and keeping it stopped; it uses the same end as after a crash. `src/metrideck/outputs/engine.py` is not changed |
| `service/bare_port.py` (new) | The terminal without a description. It belongs to one connection and ends with it |

**Desktop**

| Part | What it does |
| --- | --- |
| `desk/io_page.py`, `desk/io_panel.py`, `desk/io_terminal.py` (new) | The I/O tab: list and header; outputs, inputs and commands; terminal and registers |
| `desk/io_worker.py` (new) | Two connections for each board that is shown: one only watches, the other makes changes and is there only while the window has control. So "letting go" is an orderly end, and a crash is noticed by the service without a rule of its own |
| `desk/supplies_page.py` (new) | The tab for supplies and loads, and the questions about them when the window closes, which move there from `meters_page.py` |
| `desk/scpi_panel.py` | The new arrangement in rows; what a click does stays |
| `desk/busy_popup.py`, `desk/safe_state.py` (new) | The popup with waiting and stopping; the button and its results |
| `datalog/sources.py`, `datalog/definition.py`, `desk/log_tab.py` | Boards as a source; the trigger "is" |

Nothing in the window waits for an instrument: every request runs on another thread, and a Safe State on a connection of its
own. Colours, cards and the 1280×800 limit are those of the [design system](../../design-system.md).

## How it is tested

- **Faults:** typed lines and register writes join the existing list of faults (lost, late, garbled, restarted, one wrong
  reply), at every single message, and the test that makes up random boards. The rule to be proven stays the same: whatever
  fails, every described output ends safe, or MetriDeck says that it may not have.
- **Stopping:** a script with a supply and a board is stopped at any moment, thousands of times at random. Afterwards
  everything is off or named, and nothing the script sends is carried out.
- **The window:** each control is clicked against a simulated service: what is sent, what is shown when it fails, what
  happens when a script takes the board between press and release, when a Safe State comes meanwhile, when the window closes
  or crashes.
- **Looks:** pictures of both tabs in dark and light at 1280×800, with one board, with fifty channels, and with long names.
- **By the owner, on a real board:** **Check board** on the Arduino Mega. It is needed before the release, not before the
  desktop part is merged.

## Order of work

Each step is finished, tested and usable before the next one begins.

1. **Service:** listeners and messages, stopping a program, script names.
2. **Supplies & Loads**, the popup, the **Safe State** button, supply and load in the demo.
3. **I/O tab** without the terminal: outputs, inputs, commands, check, adding, closing; boards in the demo.
4. **Terminal:** text, registers, and the one without a description.
5. **Log.**
6. Guide, built-in help, README, ADR 001, design system, known issues, roadmap.

Expected size: about 4,000 lines of product code, three quarters of them in the desktop, some of them moved rather than new.
That is somewhat less than the first part.

## Calls to check

Decided here, and approved with the design:

1. A stopped script **stays** stopped until you allow it again or its process ends.
2. The **Safe State** button is in the tab bar, always in sight, and acts without a question.
3. After a Safe State each instrument is enabled one by one.
4. Choosing a board connects to it, which restarts most Arduinos. **Disconnect** frees the port for uploading firmware.
5. The terminal without a description is refused while MetriDeck has an output of that board on record as possibly on.
6. Closing the window does not ask about what a running script controls on a board.
7. Named values are logged as numbers, 0 for the first one in the file.
8. **Ask to release** and **Override** disappear for supplies and loads; the popup takes their place.
9. The demo gets a small script to try the popup with.
