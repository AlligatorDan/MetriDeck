# Auxiliary bench I/O and its controller: design

Date: 2026-12-23, second version. Status: approved by the owner on 2026-12-23. Steps 1 to 3 are built, and tested on
simulators only; the checks on real boards and step 4 are open. Step 4, the desktop and the Log, has a
[design of its own](2026-12-26-desktop-io-and-supplies-design.md), which is right for these where the two differ. How it is used is in the
[guide](../../guides/bench-io.md), which is right where the two differ. Roadmap: Phase 3B, `v0.5.0`.
Plan for steps 1 to 3: [Auxiliary bench I/O, first part](../plans/2026-12-23-aux-io.md).

## In short

MetriDeck switches and reads whatever is connected through a microcontroller, a Raspberry Pi or a Modbus module: relays,
fans, probes, switches. The firmware, or the program on the Pi, is the user's own. A small **description file** tells
MetriDeck what to send, how to read the answer, and which value of each output is safe. Everything else follows from
that file: CLI, Python, `pytest`, the desktop card, logging, and a simulated board for tests.

A separate, small controller in the service applies the safety rules. One of them only the board can keep: going safe by
itself when the PC has died. The file says whether the board does that, and MetriDeck shows it.

## Intent

The roadmap has relays, fans, probes and interlock inputs as the step before automated test runs (Phase 4), which need
them. They are to be as dependable as supplies and loads are since `v0.4.0`, and more flexible in what they can be.

**Decided by the owner (2026-12-23)**

1. Auxiliary I/O gets a controller of its own. It does not go through the output engine for supplies and loads.
2. In general it follows the same safety rules ([output safety](../../design/output-safety.md)), and is more flexible in
   what it does.
3. One program controls a whole board.
4. The microcontroller layer stays abstract: commands defined by the user, and replies that are parsed. The user writes
   the firmware. Packages of commands with matching firmware may come much later, not in this scope.
5. Modbus and Raspberry Pi (including Pi Zero) are included, equally abstract, with programs written by the user.
6. A bench-wide Safe State switches supplies, loads and fans at once, and everything else after them, 2 s at the latest.
7. The time without contact after which things go safe is set by the user. The default is 2 s.
8. MetriDeck does all the work of a Modbus transaction. The user gives the connection settings (IP address or serial
   settings, port, device id and so on); MetriDeck sends the actual command and logs any errors.
9. Boards without a timer of their own may have outputs. MetriDeck always says "stays on if this PC fails" for them.

For testing there are an Arduino Mega, an STM32 Nucleo and a Pi Zero. The rest of this document was a proposal, and was
approved as a whole.

## Goals

1. Read and switch the channels of a board from the CLI, Python, `pytest` and the desktop, and log them.
2. A new board needs a file, not a MetriDeck driver. Firmware that already exists can usually stay as it is.
3. Whatever fails (script, service, cable, board), every output ends at its safe value or MetriDeck says plainly that it
   may not have. If the PC fails, this holds for boards that go safe by themselves.
4. One command puts the whole bench in its safe state.
5. All of it works without hardware (`--fake`), for any description file.

## Non-goals (for now)

- **Firmware, sketches or a Pi program from MetriDeck.** The guide says what they have to do. MetriDeck does not install
  or start the program on a Pi either.
- **Sending text that is not in the file.** MetriDeck would no longer know what is switched on. Adding a line to the file
  takes a minute. Supplies and loads have the same rule.
- Automatic reactions ("off above 80 °C"): they belong to the guards of Phase 4.
- Binary protocols other than Modbus.
- Proof that a relay contact really moved. "Confirmed" means that the board says so.
- Protection against other people on the network. Boards on Wi-Fi or Ethernet belong on a trusted network.

## Anti-goals (a failure even if it works)

- **A second output engine.** That one has 2,735 lines and took many review rounds. The controller is to stay below 900
  lines. If it does not, the design has to be looked at again.
- Any change to the structure of the output engine before it has run on a real instrument.
- A description file that turns into a programming language. No conditions, no loops, no calculations beyond a scale and
  an offset.
- Saying "safe" when MetriDeck only assumes it.
- Being taken for a safety device. For anything that could cause harm, a hardware cut-off is still needed.

## Approaches

| | How | For | Against |
| --- | --- | --- | --- |
| **A. A description file for each board (chosen by the owner)** | The user's commands and replies in a YAML file, like the profiles for meters and supplies that MetriDeck already has | Any firmware, any language. The same for text and Modbus. Every file gets a simulated board for free | MetriDeck cannot know whether the firmware does what the file says. `io check` tests it |
| B. A protocol of our own, spoken by the board | The first version of this design | The board could keep more of the rules by itself | Ties users to our firmware. Not wanted now |
| C. A Python class for each board | The user writes the driver | Can do anything | Every user has to get the safety rules right again. No simulated board |
| D. The existing output engine | Teach it other kinds of outputs | One engine | Ruled out by the owner |

## The description file

It goes into the profile folder that already exists (`%APPDATA%\MetriDeck\profiles`), and uses the same words where it
can. This one describes a board that speaks text:

```yaml
format: 1
id: bench-fixture
display_name: Bench fixture (Mega)
archetype: io
connection: serial                # or tcp
baudrate: 115200

identify: { send: "ID?", reply: "bench-fixture" }        # is this the right board?
timeout_s: 2                                             # without contact for this long: everything safe
keepalive: { send: "ALIVE {timeout_ms}", reply: "OK" }   # only if the firmware goes safe by itself
error: "ERR {message}"

outputs:
  dut_power:
    send: "K1 {value}"
    reply: "OK"
    values: { off: 0, on: 1 }
    safe: off
  fan:
    send: "FAN {value:.0f}"
    reply: "OK"
    min: 0
    max: 100
    unit: "%"
    tolerance: 1
    safe: 100
    when: now                     # on a bench-wide Safe State: at once. Default: after_power

inputs:
  t_board: { unit: degC, min: -40, max: 150, faults: { open: OPEN } }
  lid: { values: { closed: 0, open: 1 } }

reads:
  - send: "STATUS?"
    reply: "K1={dut_power} FAN={fan} T={t_board} LID={lid}"

actions:
  move:
    send: "MOVE {steps:.0f}"
    reply: "OK"
    params: { steps: { min: -5000, max: 5000 } }
```

With it, this goes over the wire:

```text
MetriDeck      board
ID?            bench-fixture
K1 1           OK
STATUS?        K1=1 FAN=40 T=24.6 LID=0
ALIVE 2000     OK
```

| Part | What it is |
| --- | --- |
| `outputs` | Things with a state that MetriDeck sets. Named `values`, or a number between `min` and `max`. `safe` is required |
| `inputs` | Things that are only read. A value outside `min` and `max`, a word listed under `faults`, something that is no number (`nan`), or a value that stopped coming (`stale_s`, 5 s by default) is a fault (`range`, `open`, `invalid`, `stale`), never a number |
| `reads` | What to ask, and where in the answer each channel stands. One question may fill many channels. **Without `send`, the board is one that prints its values by itself**, and MetriDeck only listens |
| `actions` | Commands without a state of their own, such as "move 200 steps" or "start a measurement". Values in the reply are returned |
| `safe` (optional) | One line that makes everything safe, if the firmware has one. Otherwise MetriDeck sets each output, in the order of the file |

- **The answer is described by an example with names in it,** not by a regular expression. For the rest there is `regex`
  with an `example` that is checked when the file is loaded, and `json: true` for boards that answer in JSON with the
  channel names as keys.
- Only numbers within their limits and the words in the file are ever put into a command. So no input can smuggle in a
  second one.
- **Every output has to appear in one of the `reads`,** so that MetriDeck can confirm it. If the board really cannot
  report it, the file has to say `readback: none`. It is then shown as "sent, not confirmed" and never as safe.
- `identify` is required once there are outputs. COM numbers change places, and with a Mega and a Nucleo connected the
  wrong one would be switched. For Modbus it is optional (a register and its value), as not every module has one to be
  recognised by.
- An action that leaves something switched on is really an output, and has to be described as one. MetriDeck cannot tell;
  the guide says so.

### Modbus

The same file with addresses instead of text. There are no `reads`, as every channel can be read at its address.

```yaml
format: 1
id: relay-module
display_name: Relay and probe module
archetype: io
connection: modbus-rtu            # or modbus-tcp
baudrate: 9600
device_id: 1                      # a channel can name another one: several modules on one cable

outputs:
  dut_power: { coil: 0, safe: off }
  heater: { register: 4, type: uint16, scale: 0.1, min: 0, max: 100, unit: "%", safe: 0 }

inputs:
  door: { discrete_input: 0 }
  t_sink: { input_register: 1, type: int16, scale: 0.1, unit: degC, min: -40, max: 150 }
```

**The user gives the connection, MetriDeck does the transaction.** These are the settings:

| | Setting | Default |
| --- | --- | --- |
| Serial (RTU) | the port, when the board is added; `baudrate`, `parity` (`none`, `even`, `odd`), `stopbits` (1, 2) | 9600, `none`, 1 |
| Network (TCP) | IP address and port, when the board is added | port 502 |
| Both | `device_id`; `timeout_s`; `reply_timeout_ms`; `pacing_ms` (a pause between two commands) | 1; 2; 500; 0 |
| Both | `min_poll_ms`: the shortest time between two messages to one module, as some are overloaded otherwise (the owner's addition, 2026-12-23; made clear on 2026-12-24) | 100 |

They stand in the file, and each can be given for one board when it is added. So two modules of the same type share one
file: `metrideck instruments add relay-module COM9 --id relays-b --option device_id=2`.

MetriDeck chooses the Modbus function, builds and numbers the message, adds and checks the checksum, keeps the pause that
RTU needs between messages, waits for the reply and matches it to its question, splits and joins values that take two
registers, applies `scale`, and checks that the module repeated what was written. A read that failed is asked once more.
A write is never sent twice by itself.

- Addresses count from 0, as they do on the wire. Many manuals count from 1 or write 40001; the guide explains it.
- Types: `int16`, `uint16`, `int32`, `uint32`, `float32`, the last three with `word_order`. Actions write one coil or
  register.
- One cable is one board to MetriDeck, however many modules are on it. So one program controls all of them, and two
  programs never talk on the same cable at once.
- `keepalive: any` says that the module has a timer of its own that any message restarts. Text boards can use it too.
- A module that is dead takes no other on the cable with it: contact is lost when none of them answers. If an output of
  the dead one may be on, everything is made safe after `timeout_s`.

### Errors are logged

This holds for Modbus and for text boards alike. Every failed exchange is logged: when, which board and channel, what
MetriDeck wanted, what was sent and received (Modbus in hex), and what went wrong in plain words. A module that refuses a
command says so with a number; MetriDeck translates it, for example "the module has no register 40 (illegal data
address)".

- `metrideck io errors relays` lists the last 100, and the service writes them to its log file (`service.log`).
- An error that repeats is counted and not written again each time: "no reply, 37 times since 14:03:12".
- The program that asked gets the same words as an exception. `io status` and the desktop card show the last error and
  how many there were.

### Raspberry Pi

A Pi needs nothing special. The user's program on it reads lines and answers them, over the network (`tcp`) or over USB:
a Pi Zero can appear on the PC as a serial port. Or it is a Modbus server.

## Who makes things safe, and when

`timeout_s` means the same everywhere: **after this long without contact, everything is to be safe.** It can be set from
0.5 s upwards; the default is 2 s. Who makes it safe depends on the board:

| | The file has `keepalive` | It has none |
| --- | --- | --- |
| How it works | MetriDeck sends it at least three times per `timeout_s`. If it stops coming, the firmware sets its outputs to safe | Only MetriDeck can make it safe |
| Script crashes | MetriDeck makes it safe | The same |
| Service stops in the ordinary way | MetriDeck makes it safe first | The same |
| Service crashes | **The board does, after 2 s** | Its outputs stay as they are until the service runs again, which then makes it safe |
| PC dies, sleeps, or the cable is pulled | **The board does, after 2 s** | **Its outputs stay as they are** until there is contact again |
| What MetriDeck says after losing contact | "Should have gone safe by itself at 14:03:14, not confirmed" | "No contact. Outputs may still be on: dut_power" |

Boards without a timer are allowed, because existing firmware rarely has one. The status and the desktop card always say
"stays on if this PC fails" for them.

The timer in the firmware is a few lines: remember when the last `ALIVE` came, and set the outputs to safe once that is
longer ago than it said. It has one more use. **A relay between a supply and the board under test cuts the power when
the PC has died.** Nothing in MetriDeck can do that today.

The safe values are now in two places, the file and the firmware. `metrideck io check` finds out whether they agree.

### What the firmware has to do

This becomes a page of the guide.

1. Start with every output at its safe value.
2. Answer each line with one line, in order, within half a second. A job that takes longer answers at once and reports its
   progress through an input.
3. Recommended for anything that carries power: the timer above. After it has run out, wait for new commands instead of
   going back to the old values.
4. Recommended: answers that name what they are about (`K1=1`, not `1`).

And three facts about hardware that no software changes:

- While a board restarts, its pins are undefined. Each output needs a resistor that holds it at its safe value.
- Connecting to an Arduino Mega usually restarts it. MetriDeck keeps the connection open, and waits until the board
  answers `identify`.
- If the firmware hangs, its timer hangs too. The chip's own watchdog helps against that.

## The controller

One per board, in the service, with one thread that does all the talking. Safe State goes ahead of everything else. A
reply is waited for 0.5 s, or a quarter of `timeout_s` if that is less, so that one lost message does not use up the time.
Outputs and inputs are read once a second by default.

### The safety rules, compared

| Rule for supplies and loads | For auxiliary I/O |
| --- | --- |
| Real ones only through the service | The same |
| One program in control; others may read and switch off | The same, for the whole board; "switch off" becomes "make safe" |
| A decision made before a Safe State or a change of control is refused | The same |
| An ON its program never heard of goes off when the program ends | The same, for every output away from its safe value |
| A crashed program's outputs go off; a clean end leaves them | The same, with the same opt-out (`keep_outputs_on`) |
| Safe State is locked until a person re-enables it, also after a restart | The same |
| OFF counts after two replies that agree | The same, for the safe value |
| An OFF that did not hold within 3 s is sent again, at most three times | The same, but noticed however late it happens, as outputs are read all the time |
| An OFF that could not be delivered goes out later by itself | The same |
| What is on is written to disk before an ON goes out | **Simpler:** one note for the whole board, "may be away from safe", written before the first output leaves its safe value |
| After a lost ON, wait 3 s and ask a person | **Simpler:** MetriDeck reads the output. If it is not as asked, the program is told. Nothing is sent a second time by itself, actions included |
| An ON names the settings it expects | **Not needed:** an output has only one value |
| CH3 needs a person's Confirm OFF | **Milder:** an output with `readback: none` is listed as "sent, please check", and does not block the next program |
| Outputs stay on when the service stops | **The opposite:** it makes them safe first. And it does not stop for being idle while an output is away from its safe value |

**When MetriDeck does not know what the outputs are doing,** it starts from safe:

- Contact comes back and every output still reads as it was set: the program carries on. The first of them has to be read
  within `timeout_s` of the last answer before. A new connection does not start that time anew, nor does the board saying
  who it is.
- Contact was lost for longer, or an output reads differently (the board restarted) or cannot be read: everything is made
  safe, the program loses control and is told why. The same if an output with `readback: none` was away from its safe value.
- A connection counts only once the board has answered something besides `identify` and every output is as it should be. If
  it breaks before that each time, contact is lost `timeout_s` after the last one that counted.
- Once contact is lost with `keepalive: any` and an output that may be on, nothing is sent until the timer of the firmware
  has run out for certain: the board may hear MetriDeck although it cannot be heard. The same for one of several modules.
- What is to be safe is sent before anything else is read. A command at which the connection broke comes after the others.
- The note on disk says "may be away from safe" when the service starts: the board is made safe before anything else.
- A program takes control of a board that the service has not looked after so far: everything is made safe first. Only
  looking at a board never switches anything.

**Other lines, and late answers.** A board may print other things in between. A line that fits nothing in the file is
ignored, and `io try` shows it. But text has no message numbers, so an answer that comes late could be taken for the next
one. If an answer did not come in time, MetriDeck therefore asks `identify` and ignores everything before that reply. If
none comes, it opens the connection anew. Modbus TCP numbers its messages. On RTU, MetriDeck waits for a quiet line first.

## One Safe State for the whole bench

New: `metrideck safe`, `metrideck.bench_safe_state()`, and a button in the desktop. The order:

1. **At once, side by side:** every supply and load off, and every output marked `now`, such as fans.
2. **Then** all other outputs, as soon as every supply and load has given its result, but after **2 s at the latest**,
   also if one of them could not be confirmed off.
3. One result for each output, with anything that may still be on at the top.

So relays do not open under load if that can be avoided, and never wait long for a supply that does not answer. The same
order applies when a program fails that had both a supply and a board. A small coordinator in the service does this
through what the output engine already offers; the engine is not changed. `psu safe`, `load safe` and `io safe` still act
on their own instrument only.

## In use

```bash
metrideck io try fixture.yaml COM7                          # while writing the file: asks, shows, switches nothing
metrideck instruments add bench-fixture COM7 --id fixture   # a Pi: --address tcp://192.168.1.60:5020
metrideck io status fixture
metrideck io set fixture dut_power on
metrideck io set fixture fan 40
metrideck io read fixture t_board
metrideck io run fixture move steps=200
metrideck io safe fixture                                   # then: metrideck io rearm fixture
metrideck io check fixture dut_power=on                     # a test of the real board
metrideck io errors fixture                                 # what went wrong lately
metrideck safe                                              # the whole bench
```

```python
from metrideck import open_instrument

with open_instrument("fixture") as io:                      # fake=True for the simulated board
    io.set("dut_power", "on")
    io.set("fan", 40)
    io.run("move", steps=200)
    print(io.read("t_board"))                               # value and unit, or a fault
```

**`io try`** is for writing the file. It shows each line that was sent and received, and what MetriDeck understood:

```text
> STATUS?
< K1=0 FAN=100 T=24.6 LID=0
  dut_power = off    fan = 100 %    t_board = 24.6 degC    lid = closed
```

**`io check`** is for the finished board. It sets the outputs you name, reads them back and makes them safe. If the file has
`keepalive`, it then goes silent for longer than `timeout_s` and looks whether the board has gone safe by itself.

In the desktop a board is a card in **Meters**, and its channels can be logged and used as triggers in **Log**. Actions
without parameters are buttons.

```text
+- fixture - COM7 - in use by this window ---------- [ Safe State ] -+
|  dut_power   ON      [ OFF | ON ]                  safe: OFF       |
|  fan         40 %    [----o-------]                safe: 100 %     |
|  t_board     24.6 degC                                             |
|  lid         closed                                                |
|  Goes safe by itself after 2 s without contact                     |
+--------------------------------------------------------------------+
```

## How it is tested

- **A simulated board made from the description file.** It answers as the file says. It can be told what an input reads, so
  that a test can try "probe open". In our own tests it can also fail: lost, late and garbled messages, a restart at any
  moment, a hang, an output that ignores a command, one wrong reply, a firmware timer or none.
- **A written list of faults**, as for supplies and loads, run at every single exchange in CI, for a text board and for
  Modbus. The clock is simulated, so the list is to take less than a minute.
- **Modbus against another implementation:** CI runs our side against the server from `pymodbus`.
- **On real boards, together with the owner,** each with an LED and one input:

| Board | What it checks |
| --- | --- |
| Arduino Mega | Text over USB, a board that restarts when connected; later Modbus RTU over the same cable |
| STM32 Nucleo | Text over the serial port of its ST-LINK; two boards at once, ports swapped |
| Pi Zero | Text over TCP or USB; later a Modbus TCP server |

These need three small test programs of about 50 lines. I would write them for this check only, under `tools/`, and not
as firmware that MetriDeck supports. No Modbus module has to be bought.

## Order of work

Each step is finished, tested and usable before the next, with one review at its end.

1. The description file, text over serial and TCP, the simulated board, controller, service, CLI, Python, `pytest`, `io try`
   and `io check`. The guide for firmware. **First check on the Mega, the Nucleo and the Pi Zero.**
2. Modbus RTU and TCP. Check on the Pi Zero and the Mega.
3. `metrideck safe` for the whole bench.
4. The card in the desktop, and channels in the Log.

**Target size:** about 4,000 lines of product code, the controller at most 900 of them.

## What changes in the roadmap

Done together with the approval of this document.

- MetriDeck's own protocol (`MBP v1`), the firmware templates and `metrideck node` leave Phase 3B. They become a later,
  unscheduled item: ready-made packages of commands and firmware.
- The simulated thermal behaviour moves to Phase 4, where the guards need it.
- New exit criteria for Phase 3B: a text board over serial and one over TCP, and Modbus RTU and TCP, pass end-to-end
  tests through the service, with safe values, loss of contact and the bench-wide Safe State; and the three real boards
  have passed `io check`.

## Left to the builder

- Names of modules and classes. Proposed: a package `src/metrideck/auxio` beside `outputs`, and `auxio/1` as the
  capability that a program and the service have to share.
- **`archetype: io` needs a parser of its own.** The one for SCPI profiles stays as it is; the loader chooses by
  `archetype`. YAML reads a bare `on` and `off` as true and false, also as keys: the parser has to accept both.
- The connection for text. `SerialScpiTransport` is made for SCPI (it asks `*IDN?` to get back in step, and takes "?" as the
  mark of a question), so it does not fit as it is. What `TcpSocketTransport` does to take back undelivered data is
  needed here too.
- **Modbus: a small client of our own**, reading and writing coils and registers over RTU and TCP. The `pymodbus`
  client repeats requests and reconnects by itself, which must not happen with a command, and its current version needs
  Python 3.11 while MetriDeck supports 3.10. As a counterpart in tests it is just right.
- `pyserial` is an optional dependency today (`metrideck[fluke]`). Proposed: `metrideck[io]`.
- When a changed description file takes effect: never while a program is in control or an output is away from safe.
- `tolerance` for a number that is read back: 0.5 % of its range by default.
- `instruments scan` does not look for boards, because connecting can restart whatever is there.

## Where the facts come from

- An Arduino Mega restarts when a program connects to it, through DTR:
  [copy of the Arduino board page](https://download.lulzbot.com/AO-100/hardware/electronics/ArduinoMEGA_2560/ArduinoBoardMega2560.html).
  Some systems raise DTR whatever was asked:
  [pyserial API](https://pyserial.readthedocs.io/en/latest/pyserial_api.html).
- After a reset the pins of an AVR are inputs without pull-ups, and need an outside resistor:
  [Arduino forum](https://forum.arduino.cc/t/relay-turned-on-when-arduino-connected-to-power-source/639924).
- A Pi Zero can appear as a serial port or as a network adapter over USB:
  [Raspberry Pi, Using OTG mode](https://pip-assets.raspberrypi.com/categories/685-app-notes-guides-whitepapers/documents/RP-009276-WP-1-Using%20OTG%20mode%20on%20Raspberry%20Pi%20SBCs.pdf).
- Modbus addresses count from 0 on the wire, and a written register is answered with an echo of the request:
  [Modbus Application Protocol V1.1b3](https://www.modbus.org/file/secure/modbusprotocolspecification.pdf).
- `pymodbus` repeats requests and reconnects by itself:
  [its documentation](https://pymodbus.readthedocs.io/en/latest/source/client.html); Python versions:
  [PyPI](https://pypi.org/project/pymodbus/).
- Still open: whether connecting to a Nucleo restarts it. The check on the bench will show, and has a line for it in the
  [guide](../../guides/bench-io.md#checked-on-the-bench). MetriDeck works either way: it waits for the answer to
  `identify`.
