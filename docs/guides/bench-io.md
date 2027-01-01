# I/O boards: relays, fans and sensors

MetriDeck can switch and read whatever is wired to a microcontroller, a Raspberry Pi or a Modbus module: a relay in the supply line of the board under test, a fan, a temperature probe, a lid switch. You write the firmware, in any language (a Modbus module needs none). A short **description file** tells MetriDeck what to send, how to read the answer and what is safe.

What you get for it:

- the same board in the desktop app, in the command line, in Python and in `pytest`, and its channels in the [log](logging-storage-and-importers.md);
- every output back at its **safe value** when a script crashes, and on a Safe State;
- a simulated board (`--fake`) from the same file, so that a test can be written before the hardware exists.

> [!WARNING]
> **This is not a safety device.** MetriDeck believes what the board says, and a relay contact can stick. For anything that could cause harm, use a hardware cut-off as well.

**Contents:** [A board in ten minutes](#a-board-in-ten-minutes) · [The description file](#the-description-file) · [Modbus modules](#modbus-modules) · [What the firmware has to do](#what-the-firmware-has-to-do) · [What happens when something fails](#what-happens-when-something-fails) · [Commands, Python and pytest](#commands-python-and-pytest) · [In the desktop](#in-the-desktop) · [The rules](#the-rules) · [When something does not work](#when-something-does-not-work) · [Checked on the bench](#checked-on-the-bench)

---

## A board in ten minutes

Serial ports need `pip install "metrideck[io]"`. Boards on the network need nothing extra. For a module you have bought, go to [Modbus modules](#modbus-modules).

**1. Write the file.** This one is for a board that switches a relay and a fan and reads a temperature and a lid switch. Save it in your profile folder (`%APPDATA%\MetriDeck\profiles\` on Windows, `~/.config/MetriDeck/profiles/` on Linux):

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

**2. Try it.** `io try` asks the board and shows every line. It switches nothing, and the board does not have to be registered:

```bash
metrideck io try bench-fixture.yaml COM7
```

```text
> ID?
< bench-fixture
> STATUS?
< K1=0 FAN=100 T=24.6 LID=0
  dut_power = off    fan = 100 %    t_board = 24.6 degC    lid = closed
```

`>` was sent, `<` was understood, and `?` marks a line that fits nothing in the file.

**3. Register it and use it:**

```bash
metrideck instruments add bench-fixture COM7 --id fixture
metrideck io status fixture
metrideck io set fixture dut_power on
metrideck io read fixture t_board
metrideck io safe fixture                    # everything safe, and locked
metrideck io rearm fixture                   # until this
```

A board on the network has `connection: tcp` in its file, and an address instead of a port: `metrideck instruments add bench-fixture --address tcp://192.168.1.60:5020 --id fixture`.

**4. Test the finished board.** `io check` sets the outputs you name, reads them back, then says nothing to the board for longer than `timeout_s` and looks whether it has gone safe by itself. **It really switches,** so name only what may be switched now:

```bash
metrideck io check fixture dut_power=on fan=40
```

What it shows is that the board goes safe within that silence, not the exact moment. If you need to know whether `timeout_s` is kept, watch the output with a clock.

All four steps can also be done with the mouse: see [In the desktop](#in-the-desktop).

---

## The description file

### Outputs

A thing with a state that MetriDeck sets. It has either named `values` or a number between `min` and `max`.

| Key | Meaning |
| --- | --- |
| `send` | The command. `{value}` is where the value goes; `{value:.1f}` sends one decimal |
| `reply` | What the board answers. Leave it out only if it really answers nothing: then nobody hears it if the board refuses the command, and only reading the output back shows it |
| `values` | Its names, and the board's word for each: `{ off: 0, on: 1 }` |
| `min`, `max`, `unit` | For a number. Nothing outside the limits is ever sent |
| `safe` | **Required.** The value it is to have when something fails |
| `tolerance` | How far a number may be off when it is read back (default: 0.5 % of its range, a quarter of it at most). This also counts for `safe`: a Safe State says what the output really reads |
| `settle_ms` | How long the output takes until it reads its new value, 60000 (a minute) at most |
| `readback: none` | The board cannot report this output. It is then shown as "told", never as confirmed: `io safe` ends with exit code 2 and asks you to look. While it is on, even a short interruption of the connection makes everything safe |
| `when: now` | On a [Safe State of the whole bench](#one-safe-state-for-the-whole-bench): at once. Every other output waits until supplies and loads are off, 2 s at most. For a fan |

`{value:.0f}` works for numbers, and for `values` whose words on the right are all numbers.

Every output has to appear in one of the `reads`, so that MetriDeck can confirm it, or say `readback: none`.

**Words need quotes if YAML has a meaning for them.** The names `on` and `off` on the left are fine. The board's own word on the right has to be quoted if it is `on`, `off`, `yes`, `no`, `true` or `false`:

```yaml
outputs:
  dut_power:
    send: "RELAY {value}"
    reply: "OK"
    values: { off: "off", on: "on" }
    safe: off
  fan: { send: "FAN {value:.0f}", reply: "OK", min: 0, max: 100, safe: 100 }
```

### Inputs

Things that are only read. A bad value is a **fault and never a number**: `range` (outside `min` and `max`), `invalid` (no number at all, such as `nan`), `stale` (nothing new for `stale_s`), or one of the words you list under `faults`. For an output, such a word must not be a number between `min` and `max`: it could then not be told from a value.

### Reads

What to ask, and where in the answer each channel stands. One question can fill many channels. The answer is described by an example with names in it: `"K1={dut_power} T={t_board}"`. There are two other ways, for boards that need them:

```yaml
reads:
  - { send: "STATUS?", json: true, channels: [dut_power, fan] }        # {"dut_power": 1, "fan": 40}
  - { send: "TEMP?", regex: 'T\s*=\s*(?P<t_board>\S+)', example: "T = 24.6" }
  - { send: "LID?", reply: "LID={lid}" }
```

**Let each line begin with a word of its own.** A file in which a line that the board prints by itself, or its error, could also be the answer to a question is refused, with an example of such a line. A reply that is nothing but a value (`"{lid}"`) fits every line.

**Without `send`, the board prints its values by itself,** and MetriDeck only listens:

```yaml
reads:
  - { send: "OUT?", reply: "K1={dut_power} FAN={fan}" }
  - { reply: "T={t_board} LID={lid}" }                    # comes once a second, unasked
```

The board may print as often as it likes. MetriDeck looks twice a second at what has come, whatever `poll_s` says, and the last value of each channel counts. If a channel does not come for longer than `stale_s`, that is a fault. If it is an output that a script has switched on, everything is made safe then, and the script is told with an exception. What the board prints says that it is there, but its own timer (`keepalive`) still needs to hear from MetriDeck, which sees to that.

### Actions

Commands without a state of their own, such as "move 200 steps" or "start a measurement". Values named in the reply are returned. An action is never sent twice by itself.

**An action that leaves something switched on is really an output** and has to be described as one. MetriDeck cannot tell the difference: what an action switched on is not made safe by anything.

### Identify

`identify` is required as soon as there are outputs. COM numbers change places, and with two boards connected the wrong one would be switched. Give each board a name of its own.

Without `identify`, a board that only has inputs is asked the first of its `reads` after it is connected, until it answers. A board that can only be told something (`actions` and nothing else) cannot be asked at all: that it is gone shows at the next command.

`identify` also shows MetriDeck where late answers end. Without it, an answer that came too late could be taken for the answer to the next question if the two look alike, such as `"{t1}"` and `"{t2}"`. MetriDeck then does not use that answer and asks again, so for a while the board may get some questions twice. Answers that begin with a word of their own (`"T1={t1}"`) cannot be mixed up.

### Keepalive and error

| Key | Meaning |
| --- | --- |
| `keepalive: { send: "ALIVE {timeout_ms}", reply: "OK" }` | The firmware goes safe by itself if this line stops coming. MetriDeck sends it several times within `timeout_s`. It needs a `reply`: without one nobody would notice that the board no longer hears it |
| `keepalive: any` | The same, for firmware whose timer starts again with **every** line it receives. MetriDeck then keeps asking the first of the `reads` (or `identify`) if there is nothing else to say. The firmware has to know the time by itself: give the same one as `timeout_s` |
| no `keepalive` | The firmware has no such timer. `io status` says so |
| `error: "ERR {message}"` | How the board refuses a command. MetriDeck shows the message at once, instead of waiting for a reply that does not come |

Only write `keepalive` if the firmware really has the timer. `metrideck io check` finds out.

### Settings

They stand in the file, and each can be given for one board when it is added: `metrideck instruments add bench-fixture COM9 --id second --option timeout_s=5`.

| Setting | Meaning | Default |
| --- | --- | --- |
| `baudrate`, `parity`, `stopbits` | The serial port | 9600, `none`, 1 |
| `dtr` | `false` keeps the DTR line off when the port is opened, if your system allows that | as the system does it |
| `default_port` | The TCP port, if the address has none | 5025 |
| `eol` | The end of a line that is sent: `"\n"`, `"\r\n"` or `"\r"`. When reading, all are understood | `"\n"` |
| `timeout_s` | Without contact for this long, everything is to be safe (0.5 or more) | 2 |
| `reply_timeout_ms` | How long an answer may take, a quarter of `timeout_s` at most. Give it what the slowest answer needs, and some more | 500 |
| `pacing_ms` | A pause after each command, for slow firmware. A quarter of `timeout_s` at most, and half of that if `keepalive` is a line of its own | 0 |
| `boot_delay_ms` | A pause after connecting, before anything is sent | 0 |
| `poll_s` | How often outputs and inputs are read. So long it can also take until MetriDeck notices that somebody has switched something at the board itself, or that the board has restarted | 1 |
| `stale_s` | A value older than this is a fault. What MetriDeck asks for may always be as old as two rounds of reads, so with a long `poll_s` or many slow modules it is later. For what the board prints by itself, twice `reply_timeout_ms` and `pacing_ms` together at least | 5 |

### Everything safe with one command

If the firmware has one line that makes everything safe, MetriDeck can use it. Otherwise it sets each output, in the order of the file.

```yaml
safe: { send: "SAFE", reply: "OK" }
```

With an output that cannot report itself (`readback: none`), the line needs a `reply`, or the file is refused: nobody would notice if the board did not take it.

---

## Modbus modules

Relay, input and temperature modules that speak Modbus need no firmware from you, only a description file. It has **addresses instead of text**, and no `reads`, as each channel is read at its own address:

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

You give the connection and the addresses, and MetriDeck does the rest: which function to use, checksums and message numbers, the pause between messages, matching each reply to its question, and saying what a refusal means. An RS-485 adapter that sends back everything it is told is recognised, and its echo left out. A read that failed is asked once more. **A write is never sent twice by itself.**

```bash
metrideck io try relay-module.yaml COM9
metrideck instruments add relay-module COM9 --id relays
```

A module on the network has `connection: modbus-tcp`, and an address when it is added: `metrideck instruments add relay-module --address tcp://192.168.1.70 --id relays`.

| Setting | Meaning | Default |
| --- | --- | --- |
| `baudrate`, `parity`, `stopbits` | As the module is set. Many come with 9600 and `none`, others with 19200 and `even` | 9600, `none`, 1 |
| `device_id` | The number of the module on its cable (also called slave or unit address): 1 to 247, on the network also 255 | 1 |
| `default_port` | The TCP port, if the address has none | 502 |
| `min_poll_ms` | The shortest time from one message to a module until the next one to the same module (0 for no pause, a quarter of `timeout_s` at most) | 100 |
| `reply_timeout_ms`, `pacing_ms`, `timeout_s` and the others | As for text, see [Settings](#settings) | the same |

**How often is a module asked?** `poll_s` says how often *everything* is read, once a second by default. `min_poll_ms` keeps MetriDeck from asking a module more often than it can take: if the manual says "at least 400 ms between polls", write `min_poll_ms: 400`. It holds for each message to that module: questions, commands, a second attempt, and a Safe State too, because a module that is overloaded might miss the command. Several modules on one cable each have a pause of their own, and the others are asked meanwhile. `pacing_ms` is a pause between any two messages on the cable, whichever module they are for, so it counts once for each module: with three of them and a `timeout_s` of 2 s it can be 83 ms at most. MetriDeck refuses more, and says what `timeout_s` it would take.

After a serial cable has lost many messages, a module is asked as often as `min_poll_ms` allows, not only every `poll_s`, until it has answered as many questions as were lost. That takes some seconds, or minutes with several modules and long pauses. Before that, a late answer could be mistaken for a new one, and a `set` can end as uncertain.

What such a pause costs, here with 400 ms:

- Setting an output takes two messages, the command and the question whether it worked, so up to 0.8 s.
- In a Safe State the outputs of one module go to their safe values one after the other, 0.4 s apart. Those that are away from their safe value come first.
- Channels without a gap between their addresses are read in one message. A module with ten separate ones takes 4 s to read, whatever `poll_s` says. A Safe State does not wait for that, but the next `set` does.

MetriDeck also needs to hear from each module: never less than twice within `timeout_s`, and four times with `keepalive: any`, also if `poll_s` is long. That is why `min_poll_ms` can be a quarter of `timeout_s` at most. A slow line sets a limit, too: at 9600 baud one question and its answer take about 30 ms.

Names, limits, `safe`, `when`, `readback`, `tolerance` and `faults` mean the same as for text. A coil or a discrete input is `off` or `on` if you give no `values`.

### Addresses

**Addresses count from 0,** as they do in the messages. Many manuals count from 1 and put a digit for the kind of address in front:

| In the manual | In the file | Can be |
| --- | --- | --- |
| 1 to 9999, or 00001 | `coil: 0` and up | switched and read |
| 10001 | `discrete_input: 0` | read |
| 30001 | `input_register: 0` | read |
| 40001, or 400001 | `register: 0` ("holding register") | written and read |

So 40005 is `register: 4`. Some manuals count from 1 without that digit, and nothing in the number tells. If `io try` shows the value of the neighbour, subtract 1.

**Write them without zeros in front:** `coil: 10`, not `coil: 00010`. YAML would read that as 8, so MetriDeck refuses it.

### Registers

| Key | Meaning | Default |
| --- | --- | --- |
| `type` | `int16`, `uint16`; in two registers `int32`, `uint32`, `float32` | `uint16` |
| `word_order` | Which of two registers has the upper half: `big` (the first one) or `little`. If a value makes no sense at all, try the other one | `big` |
| `scale`, `offset` | The value is what stands in the register, times `scale`, plus `offset`. 246 with `scale: 0.1` is 24.6 | 1, 0 |

Coils are written one by one (function 5), and so are registers (function 6, or 16 for a value in two of them).

`values` and `faults` are what stands in the register, without scale and offset. An action writes one coil or one register, either always the same `value` or its one parameter:

```yaml
inputs:
  door: { discrete_input: 0, values: { closed: 0, open: 1 } }
  t_sink: { input_register: 1, type: int16, scale: 0.1, unit: degC, faults: { open: 0x7FFF } }
  power: { input_register: 10, type: float32, word_order: little, unit: W }
actions:
  reset_counter: { coil: 16, value: 1 }
  move: { register: 9, type: int16, params: { steps: { min: -5000, max: 5000 } } }
```

### Is it the right module?

`identify` is optional here, as not every module has something of its own to say. If yours does, such as a register with its type or serial number, use it, above all if you have several serial ports: they change places.

```yaml
identify: { register: 100, value: 7101 }
```

### Several modules on one cable

All modules on one RS-485 cable are **one board** to MetriDeck, with one file and one name. Each channel can say on which module it is:

```yaml
outputs:
  dut_power: { coil: 0, safe: off }                       # on the module with the device_id of the file
  heater: { coil: 0, device_id: 2, safe: off }            # the same coil on the next one
```

One program then controls all of them, and two programs never talk on the same cable at once.

**If one of them stops answering, the others go on.** `io status` says which one, and since when. It is asked once a second whether it is back.

- If all of its outputs were safe, or it has only inputs, your script carries on. Its inputs become `stale`.
- If one of its outputs was not at its safe value, nobody knows what that output does. After `timeout_s` everything is made safe, on the other modules too, and the script is told with an exception.
- With `keepalive: any`, nothing at all is sent to such a module then for a little longer than `timeout_s`, so that its own timer switches the output off: it may hear MetriDeck although no answer arrives. `io status` says until when.
- A Safe State goes to the modules that answer first. The dead one is tried again until it says that it is safe.
- Until then, no program can switch anything on this cable.

Two things to know when you write the file:

- `identify` is asked first on every new connection, and **nothing else is sent before the right answer**. If that very module is dead and the connection has to be opened again, the others cannot be reached either. So let it be the module with the most important outputs, or leave `identify` out.
- Waiting for a dead module takes `reply_timeout_ms` each time. With many modules on the cable, make it shorter: most answer within 100 ms. But not shorter than the slowest module needs: messages on a serial cable have no number, and an answer that takes more than twice `reply_timeout_ms` can be taken for the answer to a later question: an input then shows the value of another one ([K38](../known-issues.md#io-boards)). `modbus-tcp` has numbers.

Two modules of the same type **on cables of their own** share one file: `metrideck instruments add relay-module COM10 --id relays-b --option device_id=2`.

### Does the module go safe by itself?

Some modules switch their outputs off when no message has come for some time. The manual calls it watchdog, communication timeout, host watchdog or fail-safe. It is usually off when the module is new, and has to be set once, with the maker's program or by writing a register.

If yours has it, set it to the time you give as `timeout_s`, and add this to the file:

```yaml
timeout_s: 2
keepalive: any
```

MetriDeck then asks each module something at least four times within that time. With several modules on one cable, **every one with outputs needs the timer**: `keepalive` is a promise for the whole file. Whether it works is what `metrideck io check relays dut_power=on` finds out. It also shows whether the module goes to the same safe values as the file says. Without `keepalive`, the outputs stay on if the PC fails, and `io status` says so.

### When a module refuses

`metrideck io errors relays` shows the last errors in words, with both messages in hex:

```text
14:03:12  heater = 40: the module has no register 40 (illegal data address)  [sent: 01 06 00 28 01 90 08 3E]  [received: 01 86 02 C3 A1]
```

Channels whose addresses follow each other are read together. If the module refuses that, because it does not have one of them or takes fewer at once, MetriDeck finds out which by asking for smaller parts, and the others keep their values.

"No reply" from a serial module has nearly always one of these reasons: another `device_id`, `baudrate` or `parity` than the module is set to, or A and B exchanged on the cable.

---

## What the firmware has to do

1. **Start with every output at its safe value.**
2. **Answer each line with one line, in order, within half a second.** A job that takes longer answers at once and reports its progress through an input. Anything else that you print is ignored, if it does not look like an answer.
3. **Go safe when nobody is there any more.** This is recommended for anything that carries power, and it is the only thing that helps when the PC dies. `ALIVE 2000` means: if the next one does not come within 2000 ms, set everything to safe. Then wait for new commands, and do not go back to the old values.
4. **While that timer does not run, refuse every value that is not safe** (`ERR ...`), and always accept the safe ones. Otherwise a command that was held up on its way switches something on after the timer has run out, and nothing switches it off again. MetriDeck does its part: it sends nothing but safe values until the board has answered `ALIVE`.
5. Recommended: answers that name what they are about (`K1=1`, not `1`).

Number 3 and 4 in an Arduino sketch:

```cpp
unsigned long lastAlive = 0, aliveFor = 0;      // aliveFor 0: the timer does not run

void lookAtTheTime() {
  if (aliveFor != 0 && millis() - lastAlive > aliveFor) {
    aliveFor = 0;
    allSafe();                                  // your function: every output to its safe value
  }
}

void answer(const char *line) {
  lookAtTheTime();                              // the line may have waited for long
  // "ALIVE <ms>":  lastAlive = millis();  aliveFor = <ms>;  answer "OK"
  // a value that is not safe, and aliveFor is 0:  change nothing, answer "ERR ALIVE has to come first"
}

void loop() {
  lookAtTheTime();
  // ... read a line, if there is one, and answer it
}
```

With `keepalive: any` every line starts the timer again, also the one that switches something on, so number 4 does not apply.

**The safe values are now in two places,** the file and the firmware. `metrideck io check` finds out whether they agree.

Never use `delay()` for longer than a few milliseconds: while it waits, the timer does not run and nothing is answered.

A program on the network should accept a new connection even if it still has one: after a pulled cable the old connection looks alive for a long time. It then has to close the old one and forget what it had received on it, so that no old command is carried out late.

### Three facts about hardware that no software changes

- **While a board restarts, its pins are undefined.** Each output needs a resistor that holds it at its safe value.
- **Connecting to an Arduino Mega usually restarts it,** also if it is only to look (`io try`, `io status`). MetriDeck waits until it answers `identify`, and keeps the connection open from then on.
- **If the firmware hangs, its timer hangs too.** The chip's own watchdog helps against that. Try it on your board before you rely on it: some older Mega bootloaders do not start again after a watchdog reset.

### The network

A board on Wi-Fi or Ethernet obeys anybody who can reach it. There is no password and no encryption. Use a network you trust, or USB.

---

## What happens when something fails

After `timeout_s` without contact, everything is to be safe. Who sees to it depends on whether the firmware has the timer (`keepalive` in the file):

| What fails | With the timer | Without |
| --- | --- | --- |
| Your script crashes | MetriDeck makes the board safe, [its supplies and loads first](#one-safe-state-for-the-whole-bench) | The same |
| The service is stopped | MetriDeck makes the board safe first ([what that means for supplies](#one-safe-state-for-the-whole-bench)) | The same |
| The service crashes | **The board does, after 2 s** | Its outputs stay as they are until the service runs again, which then makes it safe |
| The PC dies or sleeps, or the cable is pulled | **The board does, after 2 s** | **Its outputs stay as they are** until there is contact again |
| The firmware hangs | Nobody, unless the chip has a watchdog | Nobody |
| One of several Modbus modules on a cable dies | MetriDeck makes the others safe, if an output of the dead one may be on | The same |

A board that gets its power from the same USB cable is simply off when the cable is pulled. What its outputs do then is up to the resistors that hold them.

A board without the timer may have outputs; existing firmware rarely has one. `io status` then always says "Stays on if this PC fails". With the timer it says what the file promises, and `io check` tries it.

One more use of the timer: **a relay between a supply and the board under test cuts the power when the PC has died.** The supply itself would stay on.

**One rule covers everything else that may go wrong with an output that is not at its safe value** (it reads something else, it is no longer printed, its answers are garbled, its module is silent). If nobody has been sure of it for `timeout_s`, everything is made safe, and the script is told with an exception. If that is not confirmed after one more round of messages, MetriDeck stops talking to the board, so that its own timer switches off. With the timer, such an output is at its safe value after about twice `timeout_s` and one round. A round is short, unless there are many channels, long pauses (`pacing_ms`, `min_poll_ms`) or a long `settle_ms`. If the service crashes and starts again meanwhile, up to one more `timeout_s` and the `boot_delay_ms` are added: the new one cannot know since when that has been so. Without the timer, MetriDeck goes on sending the safe value until the board confirms it.

While an output may still be on, MetriDeck tries to reach a lost board at least every 2 seconds; otherwise less and less often, every 30 seconds in the end. With `keepalive: any`, and an output that is not at its safe value, it first sends nothing at all for a little longer than `timeout_s`, whoever asks, a Safe State included. The board may hear MetriDeck although no answer arrives, and each question would start its timer again. So such a board goes safe after about twice `timeout_s` at the latest.

When contact comes back and every output says again that it is as it was set, your script carries on. The first of them has to say so within `timeout_s` of the last answer before the interruption, and `boot_delay_ms` is part of that time: if it is as long as `timeout_s`, every interruption ends the script's control. If it took longer, or an output reads something else (the board has restarted) or cannot be read, everything is made safe and the script is told with an exception. **That includes an output with `readback: none` that is not at its safe value:** nobody can say whether it still is as it was set, so even a short interruption ends the script's control. A connection that comes back but breaks again each time before the outputs could be read, or before a safe value got through, counts as none. If it is always the same command that breaks it (a relay that resets the USB of the board, for example), the other outputs are made safe first.

---

## Commands, Python and pytest

| Command | What it does |
| --- | --- |
| `metrideck io status fixture` | Every output and input, who controls the board, what happens if the PC fails, the last error |
| `metrideck io set fixture fan 40` | Sets an output and shows what the board then reads back. It stays so when the command ends |
| `metrideck io read fixture t_board lid` | Reads channels. A fault ends with exit code 2 |
| `metrideck io run fixture move steps=200` | Carries out an action |
| `metrideck io safe fixture` | Safe State: every output to its safe value, whoever controls the board, and locked until `io rearm` |
| `metrideck io rearm fixture` | Lets the board be used again. It switches nothing on |
| `metrideck io errors fixture` | What went wrong lately: what was sent, what came back, and why that was wrong |
| `metrideck io check fixture dut_power=on` | Tests a finished board, see above |
| `metrideck io try FILE PORT` | Tries a file while you are writing it, see above |

Each takes `--fake`, and `metrideck --json io ...` gives JSON. Exit code 2 means an error, a refused value, or an output that may not be safe, also because it cannot report itself.

`metrideck status` shows all instruments at once: who controls a board, which of its outputs are not at their safe values, and whether it is locked. If no service runs, it says so, and which outputs may still be away from their safe values by the notes of the last one, after a crash for example. `metrideck safe` then starts the service, makes them safe if it can, and says what became of each.

`status`, `read`, `errors`, `safe` and `rearm` also work for a board that the running service still has but the instrument list or the description file no longer has, or not like that. They say so, and on which port it is. The same goes for a description file with a mistake: what it said before counts for these commands, and `status` names the mistake. Nothing else can be done with the board until you correct it. If the service was started after the mistake was made, it does not know the board, and these commands fail. `metrideck status` and `metrideck safe` work in any case.

If a command fails while it controls the board, everything on the board is made safe, also what an earlier command had left on. A typing mistake changes nothing.

```python
from metrideck import open_instrument

with open_instrument("fixture") as io:          # fake=True for the simulated board
    io.set("dut_power", "on")
    io.set("fan", 40)
    io.run("move", steps=200)
    board = io.read("t_board")                  # .value, .unit, or .fault and no value
    print(board)                                # "24.6 degC" or "fault: open"
```

After an exception in the block every output is made safe. At its normal end the outputs stay as they are.

In `pytest` every output is back at its safe value after each test that has changed something. If one is not, that test fails; one that cannot report itself is a warning. Tests that only read, or only try what is refused, switch nothing, not even what `metrideck io set` has left on. With `--metrideck-fake` the board is simulated, and `io.sim` decides what its inputs read:

```python
import pytest


def test_the_board_under_test_starts(instrument):
    io = instrument("fixture")
    io.set("dut_power", "on")
    assert io.read("dut_power").value == "on"


def test_an_open_probe_is_a_fault(instrument):
    io = instrument("fixture")
    if io.sim is None:
        pytest.skip("only on the simulated board")
    io.sim.set_input("t_board", "open")
    assert io.read("t_board").fault == "open"
```

---

## In the desktop

The **I/O** tab shows one board at a time: its outputs, inputs and commands on the left, and beside them a terminal with every message. It is made for trying out a new board and for finding out why one does not work. To see it without any hardware, start `metrideck --demo`. For a full walkthrough covering both the **Supplies & Loads** (`Ctrl+3`) and **I/O** (`Ctrl+4`) tabs, the bench-wide **Safe State** button, script popups, and logging, see [Desktop Supplies, I/O & Safe State](desktop-supplies-io-and-safe-state.md).

![The I/O tab with a simulated board: outputs, inputs and commands on the left, the terminal on the right](../images/metrideck-demo-io.png)

### Adding a board, and connecting it

**+ Add board…** and then **From a file…** checks your description file, copies it into your profile folder and adds the board. If the file has a mistake, the window says what is wrong. The command line does the same with `metrideck instruments add`; options such as `timeout_s=5` can only be given there.

The board that you choose at the top is connected, and stays so while the tab is open. **An Arduino usually restarts when it is connected.** If you go to another tab, the board is let go of after half a minute, unless one of its outputs is away from its safe value.

**Disconnect** lets go of the port at once, for example to upload new firmware. It is refused while an output is away from its safe value, or while another program uses the board. After the upload click **Connect**.

### Outputs, inputs and commands

What stands there in large letters is what the board has said, never what was only clicked. **UNKNOWN** means that nobody can say, and `told on, cannot report itself` is an output with `readback: none`. An output that is away from its safe value shows that value in amber beside it.

A number is sent only when you click **Set** or press Enter. What you have typed stays in the field while the readings change. If a change fails, the reason stands below its row.

**All safe** sets every output to its safe value at once, whatever else is going on. The red **Safe State** button at the top right does what [`metrideck safe`](#one-safe-state-for-the-whole-bench) does, for the whole bench.

### Who has the board

The window is a program like any other. It is in control from your first change until every output is at its safe value again. Until then scripts can read the board, and not change it. If the window crashes, the board is made safe.

If a **script** is in control and you want to change something, a popup asks:

- **Wait until it is done.** The tab tells you when the board is free. What you clicked is not sent then: look at the board, and click again.
- **Stop the script.** Its supplies and loads are switched off first, then its boards are made safe, also if it was opened with `keep_outputs_on`. It gets an error at its next command, and nothing it sends is carried out any more. Its process goes on, so `pytest` can still write its report. **Allow again** lets a notebook use the bench again.

All safe, a Safe State and reading never need to ask.

### The terminal

```text
12:04:31.204 > K1 1
12:04:31.219 < OK
12:04:40.880 > VERSION?                          typed
12:04:40.897 ? v1.3 Dec 20                       not in the file
```

`>` was sent, `<` was understood, `?` fits nothing in the file, and `!` is an error. The service keeps the last 2,000 messages, so you also see what a script did before you opened the tab. **Hide routine polling** leaves out what MetriDeck asks by itself.

**You can send any line.** After it MetriDeck asks the board who it is and reads every output again. What your line has switched on counts as switched on by the window: **All safe** puts it back, and so does the service if the window crashes. If your line changes something that is described in the file only later, or again and again, MetriDeck notices an output that nobody has set, and makes everything safe.

> [!WARNING]
> **The limits of the file do not hold for what you type, and nothing makes safe what the file does not describe.** `FAN 900` is sent as it stands. If your line switches on something that is not an output in the file, it stays on.

**For a Modbus module** there are fields instead of a line. **Read** shows up to 125 registers or 2,000 coils by number, together with the number that manuals use and what your file makes of the value. **Write** changes registers and coils. The numbers are raw, without `scale` and `offset`. Reading is always possible, also while a script controls the module.

### A board that does not say who it is

With a wrong speed, other firmware or a swapped cable, the board does not answer `identify`, and MetriDeck sends it nothing else. To find out what is wrong, click **Terminal only…**: choose another speed or end of line, and type to it yourself. MetriDeck asks the board nothing meanwhile, and no script can use it. Everything that arrives is shown, also half a line. Bytes that are not text appear as `\x00`: a sign of a wrong speed.

**MetriDeck does not know what you switch on that way, and makes nothing safe while the terminal is open.** If you have sent anything, every output is made safe after you have closed it, as soon as the board says who it is. **Terminal only…** is refused while MetriDeck itself needs the port, to make safe what a script has left on. And a Safe State takes the port back: the terminal then says that it was closed, and why.

**Open a port…** does the same with any free COM port or network address, for text or Modbus, without a file. So you can try a new board before you describe it. If each line ends in `\r`, choose the end of line `\r\n`: that is what `println` of an Arduino sends.

### Checking a finished board

**Check board…** is `io check` with the mouse. Tick the outputs that may really be switched now, and click **Start**. You see each step, and at the end everything is made safe. **Copy result** gives rows for the table under [Checked on the bench](#checked-on-the-bench).

### Changing the description file

**Edit file** (in the menu **⋯**) opens it in your text editor. After you have saved it, the tab says that it has changed. **Use the new file** checks it, and connects again with it. All outputs have to be at their safe values, and no other program may use the board. If the file has a mistake, the old one stays in force, and you read what is wrong.

### Closing the window

MetriDeck asks about supplies and loads that may be on, including those controlled by a running script. It also asks about board outputs that may be away from their safe values. It skips boards controlled by another running program or window. **Yes** switches the listed supplies and loads off first, then makes the listed boards safe. If an output cannot report its state, check it before confirming. **No** closes without changing the outputs. **Cancel** keeps the window open.

---

## One Safe State for the whole bench

```bash
metrideck safe
```

or the red **Safe State** button in the desktop switches everything off that MetriDeck can switch off, whoever controls it, in this order:

1. **At once, side by side:** every supply and load off, and every output marked `when: now`, such as fans.
2. **Then all other outputs of the boards,** as soon as every supply and load has given its result, but after 2 s at the latest. So a relay does not open under load if that can be avoided, and does not wait long for a supply that does not answer.

The answer comes within 30 s, or later if the description file of a board says that its outputs take long (`settle_ms`, `min_poll_ms`). You get one line for each output, with what may still be on at the top, and then the commands that enable each instrument again (`psu rearm`, `load rearm`, `io rearm`). Until then nothing can be changed on it. Exit code 2 means that something may still be on, also because it cannot report itself.

| | |
| --- | --- |
| **It covers** | Every supply, load and I/O board in the instrument list. If no service runs, one is started, and what an earlier service left on is switched off |
| **It names, and cannot switch** | A supply or load whose driver is a plugin (use `metrideck psu safe NAME`), one that the running service does not have, and one that was left on and is no longer in the instrument list |
| **It leaves alone** | The generator of the oscilloscope, and everything that MetriDeck only measures with |

**When the service stops,** the outputs of all programs that still use it are switched off in the same order. A supply or load that a program left on on purpose, by closing properly, stays on. The boards go safe all the same, so a relay may then open under load. Therefore `metrideck service --stop` refuses to stop while a supply or load would stay on and a board is connected, and the tray icon asks first. Run `metrideck safe`, which switches everything off in the right order, and then stop the service. `metrideck service --stop --force` stops it all the same. MetriDeck asks the supply or load for that, so a button pressed at the instrument counts. If it does not answer within a second, what was seen last counts, and one that was on then is named as "may be on". One that no program has opened since the service started is not known to be on ([K46](../known-issues.md#io-boards)).

**A script that fails** has the same order for what it uses itself: its supplies and loads go off, and its relays wait for them, 2 s at the most. Other programs' supplies are not waited for. If the board is closed first, as in `with supply, board:`, the script does not wait: `close()` answers `unconfirmed`, and the service makes the board safe a moment later. Should that not work, `io status` and the service's log say so. A supply that the script leaves on on purpose (`keep_outputs_on`) costs those 2 s.

In Python:

```python
import metrideck

results = metrideck.bench_safe_state()          # SafeStateError if something may still be on: it has the results, too
```

`psu safe`, `load safe` and `io safe` act on their own instrument only.

---

## The rules

They are those of [supplies and loads](cli-and-python-api.md#outputs-and-safe-state), a little simpler:

- **A real board is reached only through the MetriDeck service,** which is started if it is not running.
- **One program controls the whole board.** The first one that changes something is in control until it ends. Others can read the board and make it safe, which is then always a Safe State with its lock (`all_safe()` too).
- **A crashed program's outputs go to their safe values.** To keep them anyway, for a long test for example, open the board with `options={"keep_outputs_on": True}`.
- **Safe means that the safe value has been sent, and the board has said so twice in a row since.** An output that was to go on and still reads safe is sent its safe value too. If an output later reads something else, the safe value is sent again.
- **A Safe State stays locked until a person enables the board again,** also after a restart of the service.
- **If the notes on what may still be on are damaged** (`io-boards.json` in the service directory), nobody knows what was on or locked. Every board in the instrument list is then locked until somebody enables it again with `metrideck io rearm`. The damaged file is kept as `io-boards.corrupt`.
- **The first change after a connection starts from safe.** If MetriDeck has not looked after a board so far, it makes everything safe before it carries out the change. Looking at a board never switches anything.
- **Only the MetriDeck window can send lines and write registers that are not in the file,** and only while it is in control. There is no such command in Python, `pytest` or the command line: put what a script needs into the file, as an output or an action.
- **A changed description file** is used as soon as no program uses the board (not even one that only reads) and every output is safe. Until then the old one stays in force, also for programs that connect in the meantime and after a crash of the service. The one exception: if the board can no longer be reached with the old one, the new one is used, as long as it still has every output that may be on.
- **A board that is taken out of the instrument list while a program uses it** stays with that program until it ends. Others can look at it and make it safe. A board that can be reached is made safe when it is removed. If there is no contact with it and an output may still be on, MetriDeck asks first, because nobody makes it safe any more after that. In a script, `metrideck instruments remove` refuses it then, unless you add `--yes`.
- **A board whose options do not fit its description file cannot be used.** `metrideck status` and `metrideck safe` say what is wrong. Correct the file, and the next command uses the board again and makes safe what it had left on. The service does not have to be restarted.
- **A board that is no longer in the instrument list, or whose file could not be read when the service started, cannot be switched.** If one of its outputs may still be on, `metrideck status` and `metrideck safe` say so until the board is added again on the same port, or the file is corrected and the service restarted (`metrideck service --stop`; the next command starts it). If that is not possible, because it has another COM number now, for example, look at the board yourself. Once you know that it is safe, run the command that they show, such as `metrideck instruments forget COM7 --model bench-fixture`. It counts for that model only, whatever is on COM7 now.

---

## When something does not work

| What you see | What to do |
| --- | --- |
| `another board answers here, or this one has not started` | The COM numbers have changed places, `identify` does not say what the board answers, or the board prints something else for more than 10 s after it is connected |
| `the board did not say who it is` | Wrong port, wrong `baudrate`, or a wrong end of line (`eol`). `io try` shows what does come |
| `no reply that fits`, and a line with `?` in `io try` | The `reply` in the file does not look like that line. Spaces count as one, everything else has to be the same |
| `no reply within 0.5 s` now and then | The firmware is busy (a `delay()`?), or `reply_timeout_ms` is too short. One answer that is late or lost costs nothing; if it happens all the time, your script loses control sooner or later |
| `fixture cannot be used: ...` | An option of this board no longer fits its description file. Correct the file, or remove the board and add it again with other options. All other instruments go on working |
| `nobody looks after it` from `metrideck safe` | A supply, load or board that may still be on is no longer in the instrument list. Add it again, or see [the last rule](#the-rules) if it has another port now |
| `the MetriDeck window has its port open as a terminal` | Somebody has clicked **Terminal only…** in the desktop. Close that terminal |
| `... is controlled by the MetriDeck window (dut_power is on)` | Click **All safe** in the I/O tab, or close MetriDeck |
| `... was stopped from the MetriDeck window at ...` | Somebody has clicked **Stop the script**. Start the script again, or click **Allow again** in the desktop |
| The first commands after connecting are lost, or its first line is taken for a value | The board restarts when it is connected and has no `identify`: set `boot_delay_ms: 2000` |
| `... is in use` from `io try` | The service has the board. `metrideck service --stop` lets go of it |
| `the board does not confirm the sign of life` | The board does not answer the line under `keepalive` as its file says. Nothing but safe values is sent until it does |
| `another module answers here` | What stands at the address of `identify` is not its `value`: another module, or the wrong address |
| `the module does not answer` | Another `device_id`, `baudrate` or `parity` than the module is set to, or A and B exchanged on the cable |
| `no reply with a right checksum` | Noise on the cable, a wrong `baudrate` or `parity`, or two modules with the same `device_id` |
| `The module with device id 3 does not answer since ...` | That one has no power, or its part of the cable is broken. The others go on, see [Several modules on one cable](#several-modules-on-one-cable) |
| `the output heater is out of reach` | Its module has not answered for `timeout_s`, so everything was made safe |
| `illegal data address` | The module has nothing at that address. They count from 0: 40005 in a manual is `register: 4` |
| `did NOT go safe by itself` from `io check` | The timer in the firmware does not work, or it does not cover that output |
| `no value after the silence` from `io check` | The board has not said the same twice in a row after the silence, so nobody knows whether it went safe |
| `the board set it to 0 %, the file says 100 %` | The safe values of firmware and file differ |

`metrideck io errors fixture` lists what went wrong lately, with what was sent and received. The same is in `service.log`.

---

## Checked on the bench

A few small programs under [`tools/io_boards`](../../tools/io_boards/README.md) were written for this check, and the instructions there cover each step. These examples are for testing.

On 2026-12-26, the command-line checks ran through an isolated Windows service on a USB-only Mega 2560 and Nucleo-F446RE. For each successful timer check, the board reported `on` and 40%, then `off` and 100% after four seconds of silence. This verifies firmware readback only. There was no external LED or load, and the exact switch-off time was not measured. The Mega RTU profile needed a two-second startup delay. Without it, repeated requests received no reply.

On 2026-12-29 the Nucleo passed the same checks again, with its program built with the current STM32 core (3.1.0). The program for the Mega compiles with the current Arduino AVR core (1.8.8), but was not run again.

| Check | Arduino Mega | STM32 Nucleo | Raspberry Pi Zero |
| --- | --- | --- | --- |
| Connected by | USB | USB (ST-LINK) | network |
| `io try`, `instruments add`, `io status` | passed | passed | not yet |
| `io check fixture dut_power=on fan=40`: timer check | passed by readback | passed by readback | not yet |
| Restarts when it is connected | not yet | not yet | not yet |
| Service killed with the LED on: off after about 2 s, by a clock | not yet | not yet | not yet |
| Network interrupted with the LED on: off after about 2 s | - | - | not yet |
| Unplugged with the LED on, and plugged in again: reported, and safe | not yet | not yet | not yet |
| The file of another board: refused, and only `ID?` is sent | passed | passed | not yet |

The same with Modbus:

| Check | Arduino Mega (RTU, over USB) | Raspberry Pi Zero (TCP) |
| --- | --- | --- |
| `io try`, `instruments add`, `io status` | passed | not yet |
| `io check` with `dut_power=on fan=40`: timer check | passed by readback | not yet |
| An address that does not exist: said in words, with both messages in hex | passed, reply `01 83 02 C0 F1` | not yet |
| Another `parity` and another `device_id`: no answer | passed for both | - |
| Service killed with the LED on: off after about 2 s, by a clock | not yet | not yet |
| Cable or network interrupted with the LED on: reported, and safe | not yet | not yet |
