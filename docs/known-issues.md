# MetriDeck known issues

Open gaps in what is already committed, for whoever picks them up. Remove an entry in the commit that fixes it. Which ones are planned for `v0.5.2` is in the [roadmap](metrideck-strategic-roadmap.md#maintenance-release-v052). Ideas for new features are in [planned-features.md](planned-features.md).

The entries below apply to `v0.5.1`. K7 to K15 are from the review of 2026-12-19, K58 to K69 from the one of 2026-12-28, and K70 on from the one of 2026-12-29. K1 to K6, on imports, are fixed in `v0.5.1`. "Reproduced" means with simulators or sample files: no Siglent or Rigol scope has been on the bench for these. For K70 on, it means that a test shows it or that the code leaves no other way. The supply and load entries (K16 on) are from the output engine, tested with simulators only. The I/O board entries (K31 on) are from the auxiliary I/O controller and desktop tabs.

**In `v0.4.0` only (fixed in `v0.5.0`):** with a real supply, load or SCPI meter in the instrument list, the background service ended right after its start if the desktop packages were installed, because its tray icon did not know the model. Programs then said `lost connection to the scope service`, and `service.log` said nothing. On `v0.4.0`, start the service without the icon: set the environment variable `METRIDECK_SERVICE_EXTRA_ARGS` to `--no-tray` (in PowerShell `setx METRIDECK_SERVICE_EXTRA_ARGS "--no-tray"`, then open a new window). Simulated instruments were not affected.

## Imports

| # | Gap | What happens | Basis |
| --- | --- | --- | --- |
| K58 | Two CSV columns with the same channel number | `CH2,CH2`: the second one is imported as CH1, without a warning | Reproduced |
| K59 | A word in brackets that is no known unit | `CH1 (mX)` is imported in volts, without scaling. Several importers do this with any unit they do not know, such as `mbar` | Reproduced |
| K60 | Buffers of a Rigol `.bin` file that hold no analog samples, such as digital channels, are left out | The import does not say so. A file with nothing else is refused | Found by reading the code |

## LAN scopes

| # | Gap | What happens | Basis |
| --- | --- | --- | --- |
| K7 | A fast capture (a limited depth, as Live uses) never asks whether the scope has triggered | `Capture.fresh` and `triggered` are `True` even while the scope waits for a trigger, or is stopped, and the record is an old one. The channels of a fast capture are not frozen together either, so they can come from different records | Reproduced on the Siglent simulator; Rigol has the same code |
| K8 | A scope that was opened directly stays direct if the service starts but does not answer | Two programs can then change each other's waveform source. Single setters such as `set_timebase()` do not look for the service at all. When the driver does change over, it closes the connection that works before the new one is open. A program that connects at the very moment when the service starts may open the scope directly, too | Found by reading the code |
| K9 | A capture and its settings are read in two steps | Another program can change a setting in between, and the saved settings are then not those of the capture | Found by reading the code |
| K10 | Live drops its first frame if the settings cannot be read, and stops | Only Live: Capture keeps the frame and says why the settings are missing. If Live is started again, it goes on using "Settings not read" | Found by reading the code |
| K73 | A channel that is switched off is captured and measured without an error | The numbers are those of an old or empty record. The Hantek driver refuses it | Reproduced |
| K74 | The fields of the desktop refuse "500 mV" and "500 µs" | Leaving a field that was not changed also sends its value again | Reproduced |
| K75 | **Ask to release** and **Override** on a LAN scope act on the Hantek | The wrong program can be stopped | Reproduced |
| K76 | Live keeps the settings of its first frame | A frame that is saved later gets those old settings, and nothing says that the frame on screen is not saved | Reproduced |
| K84 | The desktop shows some settings as something else | Alternating slope as Rising, a 20x probe as 1x, and a depth of 5M as 10k | Reproduced |
| K97 | Reports leave out the trigger, and the plot does not draw its level | The scopes spell `EDGE` where the code looks for `EDGe`. The same happens for a trigger on CH3 or CH4 of any scope | Reproduced |

## Signal generator and Ctrl+C

| # | Gap | What happens | Basis |
| --- | --- | --- | --- |
| K11 | After Ctrl+C, the generator can stay on if the interrupted reply arrives later than the timeout | `preserved()` loses its connection to the service, and the service has no clean-up of its own for the generator | Reproduced |
| K12 | A generator that was on, and still is, stays on while `preserved()` restores its settings | The output passes through a mix of old and new settings. If one of the settings cannot be restored, the generator stays on with a wrong one, and only the log says so | Reproduced |
| K13 | A custom Ctrl+C handler that uses the same connection can get the reply to the interrupted request, and the other way round | Only scripts that install their own `SIGINT` handler. Was already so in v0.3.1 | Reproduced |
| K83 | A change of the generator that failed can leave "Generator off" on screen | The generator is on | Reproduced |
| K89 | `metrideck gen` with new settings and `--off` writes the settings first | They reach the live output before it goes off | Reproduced |

## Closing the app

| # | Gap | What happens | Basis |
| --- | --- | --- | --- |
| K14 | Clicking **Download recording** twice clears the warning too early | Once the first download ends, closing MetriDeck no longer asks, although the second is still running | Reproduced |
| K15 | Closing can freeze the window for up to about 20 s if the scope connection is stuck | It waits for the scope's thread on the window's own thread | Found by reading the code |
| K77 | A settings file that is damaged or locked at the start is replaced by defaults when the window closes | Folders, math channels and the layout of the Watch tab are lost. Two open windows also overwrite each other's changes | Reproduced |
| K103 | Closing does not ask while the generator of the Hantek is on | It stays on | Reproduced |

## Supplies and loads

| # | Gap | What happens | Basis |
| --- | --- | --- | --- |
| K16 | The output engine binds an instrument to the first unit it sees at that address | Another unit of the same model put in its place is refused until the service is restarted | By design, for now |
| K17 | A record of what may still be on that cannot be read is set aside | `outputs-obligations.json` is renamed to `outputs-obligations.corrupt` and logged as an error. What it said is lost, so nothing is switched off for it: check the instruments yourself | By design |
| K18 | Supply and load drivers from plugins are not under the output engine | Only YAML profiles get one controller, the Safe State latch and the clean-up of a failed program. `metrideck safe` names such a supply or load as not reached | Found by reading the code |
| K19 | Closing MetriDeck does not hold other programs back while it asks. The same goes for I/O boards | A script can switch an output on after the question listed what was on. That output can stay on after MetriDeck closes; only the script's own clean-up (if it crashes or is interrupted) then switches it off | Found by reading the code |
| K20 | Removing a supply or load from the instrument list in the desktop only says what it leaves on | It does not offer to switch it off, as closing does | Found by reading the code |
| K21 | An `override()` in Python that could not confirm everything off does not keep the instrument for whoever asked | Once the open output is confirmed off, the first program to change something takes control, which may be the script that was overridden. The desktop stops the script instead, so it cannot come back by itself | By design, for now |
| K22 | An instrument that goes on reporting OFF while its output is on is believed | One false report is caught (an OFF counts after two agreeing reads, and an output seen to be ON again within 3 s is switched off again). If every report is false, MetriDeck shows OFF, and other programs may change the settings of the live output. No software can tell: use a hardware cut-off | By design: outside the [fault model](design/output-safety.md#fault-model-what-the-rules-hold-against) |
| K23 | An output switched on at the front panel within 3 s of a confirmed OFF is switched off again | It looks the same as an OFF that did not hold. Wait 3 s, or switch it on from MetriDeck. After three times within 30 s MetriDeck stops sending OFF, and shows the output as still to be switched off. The other way round, an OFF that did not hold is only noticed if MetriDeck reads the state within those 3 s: the panel does while it polls, a script that asks for nothing does not (`query()` does not count). A service that was restarted in between does not know of the OFF either | By design |
| K24 | An OFF that could not be delivered goes out by itself once the instrument can be reached, also if somebody has switched that output on at the front panel since | A cable is pulled while an output is on, and its script ends meanwhile. When the cable is back, MetriDeck switches the output off: at the next contact, or by itself after 1, 2, 5 and 10 s and then every 30 s. The service does not stop for being idle until then. Another unit at that address is left alone. An OFF that did arrive and did not work is not repeated this way: it stays shown as still to be switched off | By design (decided 2026-12-22) |
| K25 | With a disk that hangs, an OFF goes out before it is on record | It waits for the record 0.25 s at most. If the instrument then ignores that OFF, and the service dies before the disk is back, the restarted service does not know that the output is still to be switched off | By design: an OFF must not wait for a disk |
| K26 | An OFF that was sent twice can arrive late, and switch off an output that was just switched on again | A supply that carries out a command up to 3 s late: the first OFF seemed lost, was repeated, and arrives after the next ON was checked. The answer then says ON, and the output is off. The next look shows it | Reproduced on the simulator. It ends off |
| K27 | A listener of the output engine that waits with `concurrent.futures.wait()` for its own request blocks the engine | `result()` and the engine's own calls raise `WaitsForItself` there; this function of Python cannot be stopped from waiting. An OFF asked for that way goes out only when the listener returns. MetriDeck's own listener does not wait | Reproduced. Only for code that adds a listener inside the service |
| K28 | A request id used for an ON and then for an OFF protects only the ON | If the OFF is sent again with that id, it goes out again, also if the output was switched on under another id since. Use a new id for each request | Reproduced. It ends off |
| K30 | If a write is cut short by an error that is not from the connection, that connection is closed politely, and the command may still be delivered | An ON that was given up could then switch on, inside the 3 s in which MetriDeck expects that. No way to get there was found: a connection that fails throws away what it has not delivered | Found by reading the code |

## I/O boards

| # | Gap | What happens | Basis |
| --- | --- | --- | --- |
| K31 | A record of what may still be on that cannot be read is set aside, as for supplies (K17) | `io-boards.json` is renamed to `io-boards.corrupt` and logged as an error. The lock of a Safe State is lost with it, and a warning about what was left on. The first change still makes the whole board safe first | Reproduced with a damaged file. It is written in one step, so a crash alone does not damage it |
| K32 | A board is known by the port it is on | On another COM port it is a new board: the note of what was on, and the lock of a Safe State, stay with the old one. Its first change makes everything safe first | By design, for now |
| K33 | An answer to `identify` from before the connection is believed | Only something between MetriDeck and the board that keeps old text for the next connection could do that, such as a serial-to-network converter: a serial port is emptied when it is opened, and a new network connection starts empty | Found by reading the code |
| K34 | Whether an output that was just set reads right is decided by one reading, if the board has accepted the command | If the board ignored the command and that one reading is wrong as well, the program hears that it worked. The next round of reads (`poll_s`, a second unless the file says otherwise) finds out, and everything is made safe | By design |
| K35 | The warning that a board nobody looks after may still have something on is only in the service | `metrideck status` shows it while the service runs. After that it is in `service.log`, and again as soon as the service runs | Found by reading the code |
| K36 | On a cable with several Modbus modules, a dead one can keep the others out of reach if it is the one that `identify` asks | Only on a new connection: nothing is sent before the right module has answered, as it could be another cable. While the connection stands, the others can always be reached and made safe | By design. The guide says which module to choose |
| K37 | If three or more modules on one cable die at the same moment, the timers of the others may run out | Each of them is waited for once, 0.5 s by default, before the healthy ones are asked again. Their outputs then go safe by themselves, and the program loses control. A shorter `reply_timeout_ms` avoids it | Calculated, not measured |
| K38 | A Modbus RTU module that answers extremely late can still be misread | Messages on a serial line carry no number. So MetriDeck remembers what each module has not answered yet: an answer that may be the late one to another question counts for nothing, and the question is asked again. After ten times `reply_timeout_ms` it no longer expects the late answer. If that comes even later, an input can show the value of another input once, or an output can appear to have changed. A late reply that looks like a safe value followed by one wrong reading can even make a stuck output appear confirmed safe. For the same reason a `set` can end as uncertain for a while after a bad cable was mended ("that may be the late answer to an earlier command"): MetriDeck asks the module as often as `min_poll_ms` and `pacing_ms` allow, until it has answered as many questions as were lost. With the default settings that is about ten a second, so it takes seconds; with several modules, many addresses and long pauses it can take minutes. A restart of the service ends it at once. The log says `no reply within ...` again and again then. Set `reply_timeout_ms` to what the slowest module needs. Modbus TCP has numbers and is not affected | By design of Modbus RTU |
| K40 | If a module answers "busy" to a question for several channels, none of them gets a value | An address that the module does not have is found and left out, but "busy" says nothing about which channel is meant. The next round asks again | By design |
| K41 | An input that has not been read since MetriDeck has looked after the board shows neither a value nor a fault | For example on a Modbus module that has been dead from the start. `io status` names the module | Seen on the simulator |
| K42 | A board that is taken out of the instrument list while it cannot be reached is tried only once | An output may stay on. `metrideck status` and `metrideck safe` name it. Add the board again on the same port, and MetriDeck looks after it again. If it has another port now (K32), look at it yourself, then run the `metrideck instruments forget ...` that they show | Reproduced on the simulator |
| K43 | `metrideck io status` of a board that does not answer can take up to 20 s | It waits for the board to start, as an Arduino needs that after it is connected | Measured on the simulator |
| K44 | Some names of serial ports on Linux are refused | `/dev/serial0` and `/dev/pts/...` cannot be put into the instrument list. Use the port behind it, such as `/dev/ttyS0` or `/dev/ttyAMA0`, or its name under `/dev/serial/by-id/` | Reproduced |
| K45 | `metrideck instruments add` says "the running service will use it after a restart" also if no service is running | Nothing has to be done then: the next command starts the service, which knows the new instrument | Reproduced. Older than I/O boards |
| K46 | When the service stops, a supply or load that a program left on on purpose stays on, but the I/O boards go safe | A relay between them opens under load. `metrideck service --stop` refuses that and says why, and the tray icon asks first. `metrideck safe` before the stop avoids it; `--force` stops all the same. Not warned of: a supply or load that no program has opened since the service started, or whose driver is a plugin (K18), as the service does not know that it is on; and one that a program leaves on in the very moment of the stop | By design. Reproduced on the simulator |
| K47 | `metrideck io status`, `read`, `errors`, `safe` and `rearm` fail if the description file of the board has a mistake and no program uses the board | They name the mistake: correct it first. Until then nothing is on, or the board is out of reach. `metrideck status` and `metrideck safe` work in either case and say what may still be on | Reproduced on the simulator |
| K48 | A Safe State at the very moment when a changed description file is taken over can miss the board | It is safe or out of reach at that time, and the answer is `failed`, not a wrong `confirmed`. Run `metrideck safe` again | Found by reading the code |
| K49 | What happens to outputs when somebody shuts Windows down or signs out has not been tried | Expect the same as when the PC dies: a board with a timer of its own goes safe, a supply, a load and a board without one may stay on. Run `metrideck safe` first | Not tried |
| K50 | On a Modbus module with many separate addresses and a long `min_poll_ms`, setting an output can take as long as reading everything | A `set` waits until the current round of reads is over: 4 s with ten separate addresses and 400 ms. A Safe State, and everything else that makes an output safe, does not wait. Channels without a gap between their addresses are read in one message | By design. The guide has the numbers |
| K51 | After a crash of the service with an output on, the first `metrideck io status` of an Arduino Mega with `keepalive: any` can say NO CONTACT | Opening the port restarts the Mega. MetriDeck gives it only `timeout_s` to answer then, as its timer may still have something to switch off, and sends it nothing for a little longer than that. A few seconds later it is reached and made safe | Seen on the simulator, for a start of 1.7 s |
| K52 | If the disk of the PC hangs at the very moment when the instrument list is changed or read again, programs that want to connect wait for it, `metrideck safe` too | Boards and supplies that are in use are looked after all the same, and programs that are connected go on. Opening a board, `metrideck status` and `metrideck safe` wait for no disk otherwise | Found by reading the code |
| K53 | A board that says "safe" twice in a row while an output is on is believed | One wrong reply is caught, as an output counts as safe after two that agree. After two wrong ones `metrideck io safe` says "confirmed", and the output is on. If the next round of reads (`poll_s`) tells the truth, the safe value is sent again. No software can tell: use a hardware cut-off | By design, as for supplies (K22). Reproduced on the simulator |
| K54 | An answer that comes after its time counts from when MetriDeck reads it | Nobody listens between two messages, so contact with a board can seem open for up to a quarter of `timeout_s` longer than it was, or up to a second with several Modbus modules. The timer of the firmware does not depend on that | Seen on the simulator |
| K55 | If a line typed in the terminal changes something later, or again and again, everything on the board is made safe | MetriDeck reads every output after the line and takes what it finds for what was wanted. An output that changes after that was changed by nobody MetriDeck knows of | By design. Put such a function into the description file as an action |
| K56 | A board that another program uses without having it in the instrument list has no place in the I/O tab | `metrideck status` and `metrideck io status` show it, and a Safe State covers it | By design, for now |
| K57 | A question of the window that has to be answered first, such as **Delete capture**, holds up the **Safe State** button as well | Answer it, or run `metrideck safe` in a terminal window. The popups of the new tabs do not have this gap | By design of the older questions |

## Meters, logs and analysis

| # | Gap | What happens | Basis |
| --- | --- | --- | --- |
| K61 | Rise and fall time are measured between the lowest and the highest sample | Overshoot or a noise spike moves the 10 % and 90 % levels, and with them the result | Reproduced |
| K62 | The `primary` column of a SCPI multimeter in a log has no unit | What the meter measures is set at the meter. Log a named quantity such as `vdc` to get a unit | Reproduced |
| K63 | If the lists of minimum and maximum of a Fluke trend record differ in length, the longer one is cut | The rest is missing in the CSV, without a warning, and the settings file beside it counts more steps than the CSV has. No meter has sent this so far | Reproduced |
| K64 | A label of an LCR part that begins with `=` is written to the CSV as it is | A spreadsheet can take it for a formula. The same goes for the columns with the reason, the parameter, the state and the secondary value | Reproduced |
| K65 | A settings file beside a capture that is damaged is not mentioned in the Library | The capture is listed with what the other files say | Found by reading the code |
| K66 | `instrument("...")` in `pytest` with `--metrideck-fake` and a name that is not in the instrument list | The test gets a simulated Fluke 123, so a misspelt name goes unnoticed | Reproduced |
| K70 | The last runt in a record is missed if the record ends inside the next pulse | `check_no_events` passes | Reproduced |
| K71 | With a level within about 10 % of the top or bottom of the signal, no pulse is ever found | A check for pulses passes. It should refuse to judge | Reproduced |
| K72 | LCR batch: **Clear** while a part is recorded leaves the old row standing for the next part | An old PASS can be shown for a part that failed. The saved results are right | Reproduced |
| K78 | "9.91E37" with a unit, such as `mV`, is taken for a reading | A SCPI meter means "no reading" by it | Reproduced |
| K79 | `to_csv` writes the times of CH1 for every channel | They are wrong for a channel with another sample rate or trigger position. Only captures put together in Python have that | Reproduced |
| K80 | The **Analyse** tab analyses a clipped signal without a warning | The Python functions refuse it | Reproduced |
| K81 | Rise and fall time can span two transitions | If the first one turns back before it reaches the 90 % level | Reproduced |
| K82 | Hantek: a data packet that is repeated or missing is filled with zeros | The capture counts as good. The bench has not shown such a packet so far | Found by reading the code |
| K85 | Fluke 190: `set_dmm()` and `exit_dmm()` do not check probe ratio, relative mode and auto range | A setting that the meter ignored goes unnoticed | Found by reading the code |
| K86 | Fluke 199C: `set_settings()` does not notice when the meter falls into full AUTO | The 190 is checked for that | Found by reading the code |
| K87 | An LCR batch passes a part if a limit is `nan` or infinite | Typed as such, or calculated. The desktop's **Sec Max** takes it too | Reproduced |
| K90 | A changed nominal value or tolerance starts a new LCR batch | The parts measured before are dropped without a question | Reproduced |
| K91 | Two instruments of one model have the same tile title | They cannot be told apart in the **Meters** and **Watch** tabs | Reproduced |
| K92 | **Sec Max** of an LCR batch is compared with whatever secondary value the meter shows | D, Q or ESR | Reproduced |
| K93 | Fluke 123, Live: after a change at the meter, a value can have the old unit for up to 20 s | The unit is read again only that often | Reproduced |
| K94 | SCPI meters: after a change of function, the old value stands under the new name | A tile in the Watch tab stops without a mark | Reproduced |
| K95 | A report of a capture with a damaged settings file says "no settings were recorded" | Name, notes and analyses are missing as well. Belongs to K65 | Reproduced |
| K96 | Reports of captures with minimum and maximum give the maximum of the values in between | A spike of 2.5 A is reported as 2 A, and the CSV has no minimum and maximum | Reproduced |

## Command line, service and pytest

| # | Gap | What happens | Basis |
| --- | --- | --- | --- |
| K88 | Eight kinds of error end with exit code 1 instead of 2 | 1 means that a check failed. For example an unknown name in `measure`, or a missing package for Parquet | Reproduced |
| K98 | If the scope ignores the restoring of its settings after a test, only the log says so | The next test runs with the settings of the one before | Reproduced |
| K99 | After two timeouts in a row, a late reply can be taken for the answer to the next question | Not every instrument lets MetriDeck empty its replies. Refusing to go on would stop a scope that only lost one reply | Reproduced on a simulator. No clean fix known |
| K100 | Two threads of one program whose `hold()` overlap without a gap keep other programs waiting for ever | Only if both threads use one connection. Leave a gap, or give each thread a connection of its own | Reproduced |
| K101 | `usable` and `lost` of a connection notice only at the next request that the service has stopped | Until then they say what was true last | By design |
| K102 | `metrideck lcr batch` ends with exit code 0 if a part failed | The guide says 1 | Reproduced |

## Simulators and random tests

| # | Gap | What happens | Basis |
| --- | --- | --- | --- |
| K67 | The simulated LAN scopes and SCPI meters answer `0` to a query they do not know, and ignore unknown commands | A misspelt command passes the tests and fails on the bench | Reproduced |
| K68 | The simulated LC1020E lists every command of `v1.1.2` in `HELP?`, but answers only those that MetriDeck uses | `CAL:DUMP?` and `SYST:INFO?`, for example, can be tried only on the meter | Reproduced |
| K69 | The random tests of supplies and loads run one request at a time, with at most one wrong reply per run and on two models | Two programs that act at the same moment, and a slow disk, are covered only by the tests written for them. 420 random runs with two to five programs and a slow record broke no rule on 2026-12-29, but that test is not in the repository yet | Found by reading the tests |

## Small findings of 2026-12-29

All of them are planned for `v0.5.2`.

- **Files and analysis:** a Siglent `.bin` with a contradictory length reads on into the next block; the first CSV row is dropped if it has no time; a repeated key inside an inline merge in YAML is accepted; the highest line of a spectrum is never a peak; the RMS of the DC line and of the highest line is 3 dB low; the index of `cycles()` is shifted if the start was cut off; an integral goes on over a gap; a CSV column named only `A` is taken for amperes; an import does not say that its capture time is that of the file; a CSV from `metrideck fluke capture --csv` cannot be imported, and the message does not say why.
- **Scopes:** Siglent takes `CHAN1` as a trigger source and sends `CAN1`; a holdoff of 1 ns and of 2 ns count as equal; a depth of 0 or less means the whole record; **Capture all** in a LAN scope tab does not stop Live or warn before closing.
- **Fluke:** `5 MV` and `1 Ms` are taken as milli; the write timeout is not restored after a transfer; an invalid reading keeps its number; two messages give the wrong reason (190 at 40 ms/div and slower with a trigger position, and one of the 199C).
- **Desktop:** the statistics of a hidden channel stay; the old plot stays after an analysis that failed; the last reading of an LCR or SCPI meter looks current after the meter is gone; the tile of a removed instrument comes back for another one with the same name; a report prints 120 µV as 0.000, cuts notes above 32,767 characters, and does not say that a capture was imported; an error of Live has no tooltip; "may still be ON" after a failed Safe State disappears with the next reading, although the output stays marked.
- **Command line:** negative values of `--count`, `--interval` and `--every` are accepted; `baud=1M` and a burst of `1M` are refused; `psu set --ch ch3` switches the output on but reports nothing; the LAN scopes ignore `--wait` and `--computed` without a word; files written before an error stay; "confirmed" can come from the look before the last one.
- **Service, I/O boards and pytest:** the service can stop for being idle while a program connects; an OFF to a board is sent at once, but the call returns only when a stalled disk is back; a description file that was deleted is not reported; **Stop** in **Check board…** hides a problem that was already found; evidence files of tests with the parameters `+5` and `5` overwrite each other; one test of the example board passes on a dead board.

## Not checked on a real instrument

- The I/O desktop tab, bench-wide Safe State, external outputs, timed service and cable failures, and the Raspberry Pi Zero. The USB-only Mega and Nucleo passed the CLI text checks by readback on 2026-12-26. The Mega also passed Modbus RTU with a two-second startup delay. See the [bench results](guides/bench-io.md#checked-on-the-bench).
- Siglent trigger position with a delay: the two programming guides disagree on the sign, and MetriDeck follows the newer one.
- Siglent 16-bit sample order, and everything else changed for Siglent and Rigol scopes in `v0.4.0`.
- Every supply and load change in `v0.4.0`: the output engine, Safe State and its latch, control by one program, CH3 confirmation, and the closing questions have run only against simulators. So has the new tab for them.
- The OWON XDM1041 multimeter: reports by users say that it does not know `MEAS:VOLT:DC?` and the like, which the named quantities (`vdc`, `vac`, `idc`, `res`, `freq`) use. The main reading uses `MEAS1?`.
- The Siglent SDL1020X-E load: MetriDeck allows up to 7.5 kΩ in CR mode, and the data sheet says 10 kΩ. Values between are refused.
- On OpenLCR `v1.1.2`: the reply for an ESR too small to measure, which the meter shows as `--` (no part on the bench caused it; MetriDeck takes `--` as no value), and the state `overload`.
