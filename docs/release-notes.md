# MetriDeck release notes

## Unreleased

Power supplies and electronic loads: MetriDeck now shows an output as OFF only once the instrument has said so, and switches off what a failed program left on, within the limits below. This version also fixes captures and logs that could be lost, and imports that came in with the wrong scale or time. Tested with simulators and sample files only: no supply, load, or Siglent or Rigol scope has been checked on the bench yet.

### Changed

- **Supplies and loads go through one output engine in the MetriDeck service.** The engine is the only thing that talks to the instrument, so the desktop, the CLI and every script see the same state and follow the same rules. A supply or load has to be registered (`metrideck instruments add`); it can no longer be opened directly or by address alone, and an older service or client that does not know these rules is refused, as are raw commands to a supply or load. `fake=True` still gives a simulated one. See [Outputs and safe state](guides/cli-and-python-api.md#outputs-and-safe-state).
- **One program at a time controls a supply or load.** The first to change something keeps control until it closes. Others can read it and switch it off, but get `ControlDenied` if they try to change anything. A program whose output somebody else switched off, or that was taken over, gets `ControlEnded` on its next change; a change decided on what has since changed gets `StaleDecision`. A program that leaves an output it cannot report (such as SPD3303X CH3) without confirming it is off keeps others out until somebody does.
- **A script that crashes, is interrupted or never calls `close()` gets the outputs it switched on switched off.** A script that closes properly leaves them as they are. For a long unattended run, opt out with `options={"keep_outputs_on": True}` or `metrideck instruments add ... --option keep_outputs_on=true`. An output that another program has switched on since is left alone. A script that is killed is covered only if it was connected through the MetriDeck service. See [Outputs and safe state](guides/cli-and-python-api.md#outputs-and-safe-state).
- **Closing MetriDeck with an output on asks first:** switch off and close, leave on and close, or cancel. It looks at every supply and load again before it asks, and the question also lists outputs that other programs switched on. If switching off cannot be confirmed, the window stays open and says which output it is. An output that cannot report itself is then to be confirmed off by you.
- **Unsafe supply and load profiles are refused:** one with no command to switch off, with `safe_state` set to anything but `off`, with limits under an unknown name, or (new) one without `idn_match` or without a limit for every output and load mode. A refused profile is named in a warning when profiles are loaded. Lower-case load limits (`cc:`) used to be ignored and now apply.
- **CSV files whose time column is clearly uneven, or has an unknown unit in brackets, are refused.** They used to be imported with a wrong sample rate. A single missing or repeated row can still go unnoticed when the times are printed with few digits. Blank samples stay in their place as gaps.
- `set_output()` and `set_input()` read the state back where the instrument can report it, and raise an error if it does not match. A supply's voltage or current read back well above the request is an error too.

### New

- **`metrideck load status|set|on|off|safe`**, and `metrideck psu on|off|safe`, which the guide described before they existed. `--channel` works as well as `--ch`.
- **Safe State switches everything off ahead of anything queued, whoever controls the instrument,** and `psu safe`, `load safe` and the panel's button report each output as confirmed off, sent but not reported by the instrument, or possibly still on (exit code `2`). Afterwards nothing is switched on or changed, by any program, until somebody re-enables it: `metrideck psu rearm`, `metrideck load rearm`, `rearm()`, or **Enable outputs again** in the panel.
- **`metrideck psu confirm-off --ch CH3`**, `acknowledge_off()` and the panel's **Confirm OFF** record, once you have looked, that an output which cannot report itself is off.
- **`metrideck status`** shows who controls each supply and load, what is on or may be on, a Safe State in force, and what waits for `confirm-off`.
- `metrideck` exports `ControlDenied`, `StaleDecision`, `SafeStateLatched`, `Interrupted`, `UncertainExecution`, `VerificationFailed`, `WaitsForItself`, `SupplyDriver` and `LoadDriver`.
- **Siglent SPD3303X CH3** can be switched, and Safe State switches it off. The supply does not report its state, so MetriDeck shows it as UNKNOWN with what it last sent, also after you confirm it is off. After every Safe State it has to be confirmed off before anything is switched on or changed again. `metrideck psu status` lists it with the other outputs.
- `apply_output()` and `apply_input()` change a live output in a safe order.
- **Override takes over only once what the other program had on is confirmed off.** `OverrideResult.granted` and `.open` say whether it did, and the panel says "NOT taken from …" with the output to confirm if it did not.
- **A Safe State stays in force across a restart of the service,** and one that was under way is done again once the instrument is recognised.
- **An ON that may still land is counted from when it went out,** reading the output never ends that doubt, and an output that read OFF right after an ON went out needs a person's **Confirm OFF** after the next Safe State or OFF, as CH3 does. A setting whose write may still take effect stays in doubt across a restart and inside `preserved()`, and a setting that already has the value asked for is no longer written again.
- **An OFF from a Safe State or an Override blocks every program until it is confirmed,** the one that had control too; a **Confirm OFF** that another OFF overtook is refused; an Override is not granted if anything changed after it was asked for; and Safe State revisions are not reused after a restart. Programs and services from before this change refuse each other.
- **What a restarted service must know is written in order, and before the result is given:** a Safe State, an Override or a clean close is reported only once it is on record, and a record that could not be written is said (`StopResult.record_error`, the panel's error line); until one can be written, nothing more is switched on or changed. A `preserved()` block that cannot restore, is given up on, or whose program ends inside it switches off what it switched on. An OFF whose caller stopped waiting still goes out, and an Override, a `preserved()` block or a restoration whose caller stopped waiting no longer takes effect afterwards. No request to the service is waited for without end (`OutputClient(deadline_s=...)`, 150 s by default).
- **An OFF goes out whatever else the request says** (a value that is not a number, a decision that cannot be checked), and is refused afterwards. Request ids are kept whole: two Safe States whose ids differ only after 64 characters were taken for one and the second confirmed nothing; a longer id is now refused (an OFF or a Safe State goes ahead without it), and an answer about another request confirms nothing. A malformed Safe State answer counts every output as possibly on instead of raising. Profile queries must be one query on one line. `output_state()` no longer shows the last OFF while an ON is on its way. A removed supply or load whose engine is slow to stop is removed once it has. `--json psu safe` lists `to_confirm` and `record_error`, and says what to confirm before it reports a failure.
- **An ON that was lost on the way (the connection failed before its outcome was read) ends with your Confirm OFF:** the instrument's OFF is no proof while it was never seen to follow that ON, so the Safe State or OFF after it says "unconfirmed", and after a restart the supply stays blocked until you confirm. A load's mode is no longer changed while an ON of its input may still land, nor written again when the load already has it. An ON is no longer sent once a Safe State was asked for while it was being recorded, or once its caller stopped waiting; an OFF that timed out no longer changes the settings asked for with it, and an OFF or Safe State can no longer be cancelled through its future. A `preserved()` block that fails switches off what it switched off and on again. After a restart, a Safe State that was under way is done again only once the outputs left on are known.
- **A change whose program stopped waiting is no longer made afterwards:** every request says how long it is still waited for, and the service gives up on it then (an OFF still goes out). A decision now also counts the time its request took to reach the service, a Safe State still goes out on its own connection after the main one was lost to a timeout, and a **Confirm OFF** is refused if the service was restarted since the OFF it is about. An OFF goes out even when its numbers are far out of range. `close()` no longer waits past the deadline, a late Safe State answer no longer makes `output_state()` show an older state, and a confirmation without a generation is about the program's own last OFF. **Override** in the panel needs the panel's own look first, closing asks about every output after a look that failed, the panel says when a Safe State could not be put on record, and `--json psu safe` gives its result even when closing fails afterwards.
- **Nothing but an OFF is sent once it is no longer wanted:** the last check before an ON, a setting or a mode change is now made right before it is sent, after the last look and the record, so a Safe State, a timeout or a takeover during either stops it. A `preserved()` block no longer changes the settings of an output whose OFF is not proven, nor switches it back on, and says it may still be ON; a block given up on while it finished switches off what it switched back on. A Safe State asked for again with the same id after its program's connection was lost is answered instead of done again. A rearm is on record exactly as it is in memory, even when writing it fails. An OFF after an ON that was lost but then seen ON is confirmed normally again.
- **Requests carry their deadline, and the time on the way counts (service contract `protected_outputs/5`, restart the service after updating):** a change that arrives after its program stopped waiting is refused before anything is done, and a change, rearm or confirmation without its timing is refused (an OFF still goes out). What a change returns comes with the view it was taken in, so neither a late Safe State answer nor a repeated request can make `output_state()` show an older state. `acknowledge_off(generation=...)` needs `incarnation=` as well. `close()` keeps to short deadlines.
- **The panel decides on what it shows:** **Confirm OFF** is about the OFF the panel showed when you clicked, never one it learned of a moment later; **Override** needs the panel's own look at the program in control, not only what the service published; a Safe State that both failed and could not be put on record says both; and after a look that failed while closing, outputs show UNKNOWN instead of their last state.
- **The last check before an ON, a setting or a mode is made by the connection itself, after its pacing**, so a Safe State or timeout during that pause stops the write. A rearm shows latched until it is on record. A refusal or a `preserved()` block says an output was switched off only when the instrument confirmed it, and otherwise that it may still be ON. What a change returns shows the settings it verified.
- **A request to a supply or load must say, as numbers, when it was decided and until when it is waited for;** one that does not, or whose times this computer's clock cannot give, is refused (an OFF in it still goes out, alone). A rearm that waited past its time does nothing; a restoration that finished after its time, or whose program left before hearing of it, switches what it re-enabled back off. A script's view and authorization never go back to older ones when answers cross on two threads.
- **The supply and load panel decides on what it has painted.** A click (ON, Apply, Enable outputs again, Override, Confirm OFF) is about what the panel showed when the button went down; a change it had learned of but not yet shown, or one that came while the button was held, makes it refuse and say so. The first look no longer hides a newer ON another program made, the control line names the program in control now, and a Safe State asked for before the panel connected also says when it could not be put on record.
- **Nothing follows an OFF that is not proven:** an OFF sent together with new settings or a load mode now changes nothing else unless the instrument confirms the output is off, and says it may still be ON; an OFF is never followed by an automatic ON. A reading taken while a setting may still arrive is not shown, and a rearm unlocks only once it is on record, so nothing decided while it still showed latched goes through. A Safe State or timeout that comes while an ON is being handed to the connection comes after it.
- **A `preserved()` block that has ended no longer affects the end of its script:** closing a script after a block that changed nothing, or after switching an output off and on again later, leaves the outputs as they are; only a restoration still under way when the script ends has what it switched back on switched off. An ON in a block that timed out before it was sent no longer makes the restoration switch the other outputs off and on. An **Override** that is carried out only after its program stopped waiting changes nothing, and one whose time runs out while it switches the other program's outputs off does not take control.
- **The panel's boxes show the settings another program made**, and **Output ON** goes on only at what they show: it reads them first if it does not know them, and asks you to apply a value you typed. Dragging off a button and back while holding it no longer counts as a new press. The window's **Override** question names the program the panel would take control from, and a Yes after that program changed does nothing. After the service restarted, a late update from before the restart no longer changes what the panel shows.
- **An ON goes out at the settings it was decided on, or not at all:** `apply_output(..., on=True, expect_volts=, expect_amps=)` and `apply_input(on=True, expected_mode=, expect_level=)` are checked against the instrument right before it is switched on; if a setting differs, nothing is switched on (`StaleDecision`). The panel's **Output ON** and **Input ON** send what their boxes show, so an ON clicked while an Apply was still on its way, or after another program changed a setting, no longer goes on at a value the panel did not show. Restart the service after updating.
- **Clicks and restarts in the panel:** letting go of a Space pressed elsewhere no longer clicks Confirm OFF or **Enable outputs again** while the mouse holds it down. After the service restarted, a later update from the old run no longer clears the "may be ON" the panel shows until it has looked itself, and an old update repeated after that look no longer makes it read everything again.
- **Output ON goes on at exactly what the boxes show:** an ON checked against the instrument's settings now refuses any difference the panel would show (a current applied as 0.006 A while 0.001 A is shown again no longer passes as "within tolerance"), a value that changes in the boxes while you hold the button down makes letting go do nothing, an older Apply finishing no longer takes over a value you typed again since, and a setting on an exact half step (5.0625 V) no longer blocks ON. An output whose settings cannot be read back is not offered ON in the panel (OFF still is), instead of asking for a read again and again. For scripts, `expect_volts`, `expect_amps` and `expect_level` now have to be exactly what the instrument reports (pass `result.output.v_set`, not the value asked for, which the instrument may have rounded).
- **After the service started again, the panel waits for its own look:** once updates from two runs of the service have come, none is shown, also from the run the panel had looked at before, until a look of its own settles which one it is talking to; an update that comes while that look is under way makes it look again, so a newly started service's ON is seen instead of being taken as checked.
- **ON goes on only at exactly the settings read:** a current read as 0.0004 A (shown 0.000 A) that is 0.0006 A by the click (0.001 A) is refused, as any change of the setting read is. An Input ON refused because the load is in another mode now shows that mode and its level, instead of the mode it was read in.
- **An output stays on after a script only if the script knows it is on:** every answer that says an output was switched on is now confirmed back to the service by the script's side (automatically: nothing to change in a script). Until then any end of the script switches the output off, also with `keep_outputs_on`: when its wait timed out, when the answer was lost on the way, or when it ended while its ON was being finished. The same goes for what a `preserved()` block switched back on. An output with an earlier ON that may still arrive is switched off too. Ending a script now returns once what it had to switch off has been switched off, with what was not confirmed. While another program's end is still being settled, taking control is refused as long as that program answers for an output that may be on. A change admitted just before another program's end left an output owed OFF is no longer written to it, and a `preserved()` block that restores nothing switches off only the ON it made, not one its script made again since.
- **An OFF that did not take is always sent again and reported:** also for an output nobody answered for (left on by a script that closed, or switched on at the instrument): the program that asked for the OFF answers for it until it is confirmed, so its end switches it off again and says what was not confirmed, instead of returning nothing while the output was still on. The same holds for an OFF inside a `preserved()` block that seemed to have worked. An OFF an **Override** or a Safe State asked for now blocks every program until it is confirmed, whatever the program is called: one named like `<script>` could still raise the voltage.
- **Closing twice, and a restoration that fails, say what happened:** a second `close()` (after a timeout, or from another thread) waits for the first and returns the same results or raises the same error, instead of returning an empty list while an output may still be on. The report of a `preserved()` block names every output it could not switch off again, or that only you can confirm is off, and nothing is switched back on if one of the outputs could not be restored. Stopping the service waits for programs whose outputs are still being switched off.
- **An OFF counts only when the instrument has said so twice in a row, and has to hold:** an output that reads ON again within 3 s of a confirmed OFF is switched off again (at most three times in 30 s, then it stays shown as still to be switched off), also if somebody pressed ON at the front panel in that time. One false OFF reply could end a program's responsibility for a live output, let a `preserved()` block or another program raise its voltage, or make a program's end report it as off. Whatever switches several outputs off now reports what the last read of the instrument says. See [what software cannot promise](guides/cli-and-python-api.md#what-software-cannot-promise).
- **`metrideck psu set ... --off` and `load set ... --off` are one request with their settings:** nothing is set on an output whose OFF did not work, and a load is not switched on again by its new mode. `metrideck psu off` without a channel reads every output once more after the last OFF, and reports one that is on again as possibly still on.
- **An OFF that did not work is not undone by what follows:** a load's mode change, or the end of a `preserved()` block, switched such an output on again. A program that switches it on again itself, and is told that it is on, keeps it on when it closes. A `preserved()` block names every output that was on before it and was not switched on again, logs what only you can confirm, and keeps its report in `last_preserved`.
- **A request is never done twice, and nothing waits for itself:** a late copy of a request whose result is no longer kept is refused (an OFF still goes out). A request made inside a listener of the engine raises `WaitsForItself` instead of blocking it. A driver that was connected again after `close()` is closed again at the end of its `with` block.
- **An ON a script was not told of goes off when the script ends:** if a request that switched an output on is then cut short (another program switched something off meanwhile, say), the script is told it was cut short, and the output is switched off when the script ends, also with `keep_outputs_on`, unless the script asks for the ON again and is told it is on. A script that ends while its ON is still being checked has that output switched off; one whose second ON to an output already on never went out keeps the first. A `preserved()` block that restores nothing switches off what it switched on even if the script ends at that very moment. An OFF with new settings now also changes nothing if the output reads ON just before the settings are written. A refused ON shows the settings the instrument really has.
- **The panel's readings are of the state shown next to them:** a read answered late no longer puts an old voltage next to a newer ON, measurements taken before an output switched are not shown after it, and a failed read blanks them. Before the panel's own first look, updates from two different service runs no longer turn an output that is ON into OFF; the panel looks itself, and tries again on the next update if that look failed (also when it could not connect at all, instead of trying without end). A Space let go that was pressed elsewhere no longer ends a mouse press on Confirm OFF or **Enable outputs again**, and a press interrupted on the way (focus moved, the button disabled or hidden) is refused rather than taken as a fresh click.
- **Fewer ways for an output to be left on unseen:** a `preserved()` block whose restoration timed out switches off what it switched on even if the script ends at once; an output that reads ON again after an OFF sent with new settings is not changed and stays answered for; a script that ends, lets go or is stopped while an ON is on its way has that ON switched off; and the reported settings are blank while a new setting is on its way or being checked.
- **The panel shows what other programs switch on and off** from what the service publishes, without waiting for its own next look, also before its own first look. A panel that can no longer look shows its outputs as "may be ON", and closing asks about every output it could not look at. A Safe State clicked before the panel connected goes on the threads kept for Safe State, and closing the panel never closes the connection a Safe State still needs.
- **One wrong reply no longer decides anything:** whatever an ON or a finished OFF depends on (a state, a setting, a load's mode, which instrument it is) is asked until two replies in a row agree. A single false "ON" could end the doubt about an ON that was still on its way, and a single wrong number could let an output go on at other settings than its script had asked for, let a `preserved()` block end with settings it had not restored, or let a setting that arrived late undo a newer one on a live output. This takes one more query for each ON and for each setting it is decided on, and two for each setting that is written.
- **An OFF is on record before it goes out,** also for an output nobody answered for, so a service that dies at that very moment switches it off when it is started again. An OFF or a Safe State also goes out with a request id that another request has used.
- **An OFF that could not be delivered goes out by itself:** after a pulled cable, a network failure or a supply without mains, an output whose script had ended stayed on, shown as still to be switched off, until somebody asked for OFF. Now the OFF goes out as soon as the instrument can be reached again, and the service does not stop for being idle until then. This also switches off an output that somebody has switched on at the front panel meanwhile.
- **A slow or hanging disk no longer holds up an OFF or a Safe State:** what the service has to remember is written by a thread of its own, and an OFF waits for that a quarter of a second at most. With a disk that took 2 s for each write, a Safe State went out 7.5 s late; now about 0.35 s. An ON or a setting that waits for such a write is not sent if something is to be switched off.
- **A request that arrives again is not done again, however old it is:** after 100,000 further requests of the same program, a copy of an old ON was taken for a new one.
- **One wrong reply cannot hide an output that came on again, nor another unit:** within 3 s of an OFF every look asks twice, and a new connection asks twice who is there.
- **A command cannot arrive long after its connection has failed:** with a LAN instrument, the system went on sending what had not arrived for some 20 s. After a pulled cable or a network failure, an ON could switch the output on when MetriDeck had long given it up. What is undelivered is thrown away now (this goes for LAN scopes too).
- **An answer names the settings that were there already:** `result.output.v_set` (or `i_set`, `level`, `mode`) was `None` after a change that had nothing to change. Passed on as `expect_volts`, as the guide says, that ON was not checked against anything.
- **An output that was to be off stays off:** a load that came back on after its OFF was switched on again by its script's next mode change; an output that another program had switched off, and that came back on by itself, stayed on after a `preserved()` block that was cut off; and one switched on again after an OFF that had not worked stayed on after its script had ended without hearing of it.
- **Imports:** Teledyne LeCroy `.trc` files, Rigol `RG03` files and the MSO5000's own variant of `RG01`.

### Fixed

- **Apply could send values nobody chose (power supplies and electronic loads):** clicking **Apply** before the panel had read the instrument sent the boxes' starting values. Apply now sends only the boxes you have changed, and each load mode keeps its own level. Affects v0.3.0 and v0.3.1.
- **Unknown is no longer shown as OFF:** a supply or load panel starts as UNKNOWN, shows a live output as ON even when its measurement fails, and goes back to UNKNOWN when the connection is lost. Voltage, current, mode and level boxes show the instrument's own settings until you change them.
- **Changing a live output:** a supply lowers one setting before it raises the other, and a load changes mode with its input off, instead of passing through a mix of old and new settings.
- **`preserved()` switches an output back on only if all of its settings were restored** and no other program has switched it off meanwhile. It leaves the settings of an output that does not go off as they are.
- `metrideck psu set --voltage 40 --off` switches off even though the voltage is refused.
- A panel whose connection was lost connects again on the next click.
- A serial reply that arrives after its timeout is no longer taken for the answer to a later command, however late it is. MetriDeck asks the instrument for its identity first, and trusts nothing it says until that arrives. A serial instrument that does not answer `*IDN?` is connected again after a timeout.
- `metrideck psu safe` is an error if the driver does not report a result for every output.
- **Safe State is no longer lost when you close the panel (power supplies and electronic loads):** clicking **All Outputs OFF (Safe State)** or **Input OFF (Safe State)** while another command was running, then closing the panel or MetriDeck, dropped the click and left the outputs on. MetriDeck now switches them off first, then closes; if that fails it stays open and says so. Affects v0.3.0 and v0.3.1.
- **Closing MetriDeck** waits for a LAN scope frame you asked to save, asks first if a recording is being downloaded from a meter, and no longer ends while the scope connection is still busy.
- **A log goes on when its `.json` file cannot be written for a moment,** for example while a sync program has it open. The rows were never affected, but the log used to stop.
- **LAN scopes:** if a program is killed in the middle of a capture that went through the service, the service starts the scope again instead of leaving it stopped. A script that opened the scope directly moves to the service once one is running. A setting that cannot be read no longer costs you the capture. A record captured while the scope was waiting for a trigger is no longer called a new one.
- **Siglent and Rigol waveforms:** Siglent's 16-bit samples were read in the wrong byte order, and the trigger could be on the wrong side in Siglent captures with a delay and in Rigol files. Siglent's two programming guides disagree on the sign of the delay; MetriDeck follows the newer one.
- **CSV imports** use the units in the headings (`mV`, `A`, `ms`). A time heading of only `t (ms)` is not recognised yet, and its units are then ignored.
- **Signal generator after an error or Ctrl+C:** `preserved()` switches the generator off first if it was off before, even if another setting cannot be restored, and switches it on again only if its own settings were. Ctrl+C in the middle of a request no longer breaks the connection that this needs. If the interrupted reply never arrives in time, the generator can still stay on.
- A capture that cannot be written no longer destroys the file it was to replace (`metrideck fluke capture --npz`), and two captures saved at the same moment in different formats no longer share a name.

## v0.3.1 — Fluke 199C capture depth and Replay

Built on `v0.3.0`. The Fluke 199C now captures up to ten times as many points per screen, and the 199C and 190-202 panels can save a past screen from the meter's replay buffer. Both were checked on a real 199C (firmware `V08.04`).

### New

- **Fluke 199C capture depth:** the 199C panel's **Depth** box and `metrideck -i fluke199c fluke samples normal|smooth|fast` set the meter's acquisition mode. With glitch detect off a capture is up to 3,000 16-bit samples per input instead of 300 min/max pairs: 3,000 from 100 ns to 5 µs/div, 2,400 at 10 µs/div and slower, 1,200 at 200 ns/div. Picking a Depth while AUTO is on leaves AUTO through setup register 15 first.
- **Partial sweeps are labelled (199C, 190-202):** from about 100 ms/div the meter sends only the part of the sweep it has drawn. The capture keeps it and says so in a `Fluke partial sweep` setting (for example `813 of 2400 samples (406.5 ms of 1.2 s)`), on the panel and from `fluke capture`, `fluke memory recall` and `-i <meter> capture` (text and `--json`). Inputs of different lengths are cut to the shorter one when the display was held, and refused with the reason when it was running.
- **Replay row (199C, 190-202):** pick one of the meter's past screens (up to 100), and **Capture frame** saves it with `Fluke replay frame` and `Fluke replay screens`. The meter stays in Replay until **Back to live**, which is offered only while the meter holds a screen: it empties the meter's replay buffer, which then refills about a screen per sweep. **Capture frame** is greyed out while the buffer is empty. On the command line, `metrideck -i fluke199c fluke replay -f -3` now works on a 199C too.

### Fixed

- **Saving on Windows:** writing a capture or a settings file retries briefly when another reader, such as the Library's file list, has the file open for a moment, instead of failing with a sharing violation.

### Docs

- New guides: CLI & Python API, Fluke ScopeMeters & OpenLCR, logging, storage & importers, troubleshooting & the service, and writing drivers & plugins. The README is shorter and has a new overview GIF.
- The in-app help has a Depth and Replay entry, and the README and roadmap list the 199C's capture depth and replay.
- GitHub releases now carry the version's changelog from these notes.
- Removed the FreeScope 0.1.0 beta draft notes.

### Verified on the bench

The Fluke 199C (firmware `V08.04`, COM6) was checked on 2026-12-17. Details are in section 199C-7 of `docs/hardware-notes.md`.

- **Acquisition writes:** written and read back through MetriDeck's own set path with AUTO off. All 16 of the 199C's settings checks passed, the new Acquisition one among them.
- **Capture depth:** a whole screen of input A came back as 16-bit samples.
- **Replay:** a past screen came back as 300 min/max pairs. The oldest screen the meter held was taken and one older was refused, and the buffer started again after Back to live.
- The meter was left as found.

### Known limitations

- **199C:**
  - A past screen from Replay is always 300 min/max pairs, whatever the Depth.
  - AUTO on the meter switches glitch detect back on. The Depth box follows on the next Refresh.
  - There is no Full record length (`fluke samples full` is refused).
- **Replay:**
  - When the meter refuses a replay request, the message is the meter's own protocol wording.
  - A normal **Capture** while the meter stays in Replay saves that past screen without the replay labels.
- **190-202:** for a few seconds after you change the timebase on the meter's front panel, Live can label a frame a partial sweep when it is not.
- **Untested models:** the 192C, 196C, 215C and 225C have no Replay row; they are protocol-compatible only.

## v0.3.0 — Multi-vendor SCPI drivers, LAN oscilloscopes, pluggable storage & external capture importers

Phase 3A of the [roadmap](metrideck-strategic-roadmap.md) (P3.1–P3.3), built on `v0.2.1`. All new instrument drivers, storage backends, and waveform importers are headless-first (zero `PySide6` imports) and work across the CLI, Python API, `pytest`, `--fake` simulators, and Desk UI.

### New

**SCPI driver foundation & declarative YAML profiles (`P3.1`)**

- Added pure-Python `TcpSocketTransport` (port 5025 / LXI raw sockets), `SerialScpiTransport`, and optional NI-VISA backend fallback alongside `pyvisa-py`.
- Added formal capability protocols (`WaveformSource`, `ScalarMeter`, `LcrSweeper`, `SignalGenerator`, `PowerStimulus`, `ElectronicLoad`) and `metrideck.drivers` entry-point plugin discovery integrated into `service/slots.py` and `instruments/registry.py`.
- Added declarative YAML SCPI profile loader (`scpi_profile.py`) supporting command settling/pacing delays, response regex/unit parsing, quirk scale transforms, and safe-state `preserved()` rollbacks.
- Bundled 5 SCPI profiles (labelled protocol-compatible with `--fake` simulators):
  - **Bench DMMs:** OWON XDM1041 (USB-serial + `FREQ` quirk scale transform) and Siglent SDM3045X (LAN).
  - **Programmable DC Supplies:** OWON SPE6103 (USB-serial) and Siglent SPD3303X-E (LAN + 300 ms command settling delay).
  - **Electronic Load:** Siglent SDL1020X-E (LAN).
- New headless CLI groups: `metrideck drivers list`, `metrideck meter read|watch`, and `metrideck psu status|set|on|off|safe`.
- Integrated SCPI meters into the Desk **Meters** watch deck and **+ Add instrument…** dialog (LAN `host:port` and serial endpoints).

**Zero-driver LAN/TCP oscilloscopes (`P3.2`)**

- Added pure-TCP SCPI oscilloscope drivers for **Siglent HD** (`SDS802X HD` / `SDS804X HD`, sharing SCPI dialect across `SDS1000X HD` / `SDS3000X HD` / `SDS7000A`, using `WAVEDESC` + chunked `:WAV:DATA?` + `:WAV:INT` thinning) and **Rigol DHO** (`DHO802` / `DHO804` / `DHO900`, IEEE 488.2 block reads with STOP-and-restore full-record capture), plus deterministic TCP loopback simulators (`FakeSiglentHD`, `FakeRigolDHO`).
- Added shared `ScpiScopePanel` in **Waveforms** and integrated LAN scopes into **All instruments** (`BenchView`), **Capture all**, and `metrideck -i <scope> capture|measure`.

**Pluggable large-capture storage (`P3.3`)**

- Added `CaptureStore` (`save_capture_data`, `load_capture_data`, `inspect_capture_metadata`) supporting **NPZ** (default `<= 1M` pts), **Parquet** (`pip install "metrideck[parquet]"`, ZSTD compression, 250k row groups), and **HDF5** (`pip install "metrideck[hdf5]"`, chunked gzip datasets).
- Supports atomic writes, slice-on-read (`start`/`stop`), header-only Library metadata inspection, consistent fingerprints across all three formats, and automatic `auto` dispatch above 1M points with graceful fallback when optional packages are absent or channel lengths differ.
- Extended `Library`, `CaptureRecord`, `metrideck capture --out --format auto|npz|parquet|hdf5`, and `metrideck find|stats|spectrum --from` across `.npz`, `.parquet`, `.pq`, `.h5`, and `.hdf5`.
- Excel **Report** builder caps raw per-channel CSV exports at `500k` points (`DEEP_CSV_LIMIT`), linking the full-resolution Parquet/HDF5 capture instead of blowing up RAM/disk.

**External capture importers (`P3.3`)**

- Added headless pure-Python importers (`metrideck.import_capture` / `metrideck import <file>` / Desk **Library → Import…** and **File → Import capture…**, `Ctrl+I`):
  - **CSV (`csv`):** Auto-detects Rigol (`X,CH1,CH2,Start,Increment`), Siglent (`Second,Volt` + header block), Tektronix (5-column inline & header preamble), European semicolon/decimal-comma CSVs, and generic / MetriDeck CSV exports.
  - **Rigol `RG01` `.bin` (`rigol-wfm`):** Published 16B + 140B + 16B + float32 layout (`DHO800/900/1000/4000`, `MSO5000`).
  - **Tektronix `.wfm` (`tek-wfm`):** `:WFM#003` (077-0220-xx) little/big-endian int/float payloads with label channel detection and precharge/postcharge curve offsets.
  - **Siglent `WAVEDESC` (`siglent-bin`):** Raw `WAVEDESC` `.bin` / `.trc` captures preserving `wave_source`, probe attenuation, offset, and sparsing.
  - Legacy Tektronix `:WFM#001`/`:WFM#002`, Rigol DS1000Z `.wfm`, and Siglent USB `.bin` v1/v2/v4 containers are explicitly rejected with actionable errors (exit code `2`) rather than guessed.

---

## v0.2.1 — Meter workspace, Fluke 190-202, OpenLCR & Waveforms redesign

Phase 2 of the [roadmap](metrideck-strategic-roadmap.md) (P2.1–P2.4), built on `v0.2.0`, plus full hardware-verified Fluke 190-202 (`V11.46`) integration and the Scope-First Canvas Waveforms redesign. The layout follows [ADR 001](adr/001-meter-workspace.md): **Waveforms** holds the bench oscilloscopes, **Meters** holds the Fluke ScopeMeters and the OpenLCR, and both feed the shared Log, Analyse, Library and Report tabs.

### New

**Meters tab and live watch deck**

- A watch deck of live tiles above the selected meter's workbench:
  - Presets, `Auto` or 1–4 tiles per row, and per-row heights you drag (double-click resets).
  - **+ Add tile** grouped by meter and channel, and rolling min/avg/max sparklines.
  - **Trend: Rel** / **Abs**, **Reset stats** (deck-wide or per tile), and **Hide Tiles** / **Show Tiles**.
  - Named tile layouts: save, recall and delete them, or import and export them as JSON.
  - Everything is kept in `metrideck.json`.
- **Live All** starts when you open Meters and stops when you leave. **Pause** / **Resume** stays as you set it. Every meter's first reading is read at once, in parallel.
- **Hantek tiles.** Tiles for CH1/CH2 V rms, Vpp, Vavg, Vmax, Vmin, frequency, period, duty, rise and fall are computed from the streamed frame. Selecting one opens a read-only Hantek view, a Meter view or Waveform view, with **Open in Waveforms**.
- **Fluke 123 tiles** show units: live polling reads the meter's setup on its first tick, and every 20 s after. A tile's measurement selector sets the meter up for that reading.
- **Fluke 199C tiles** name the reading they want: V rms, V AC, V AC PWM, V peak-to-peak or Hz, on input A or B.
  - Picking one the meter isn't showing sets the meter up, with R1 or R2 chosen to save writes.
  - A third different reading is flagged, and the meter is left alone.
  - A refused change puts the tile back to what its display shows.
- **A 199C in AUTO no longer blocks changes.** The app leaves AUTO by recalling setup register 15, then writes the setup AUTO had chosen with AUTO off, plus your change. Every write saves a backup first.
  - Once, on the meter: press MANUAL, then **Meter → Store setup → 15**.
  - Press AUTO on the meter to autorange again.
- Picking a Fluke 123 or 199C in **Waveforms** opens it there, in its waveform view. It is the same panel the Meters tab uses, handed back when you switch tabs.

**Fluke family**

- Profiles for the Fluke 124/125 (120 family) and 192C/196C/215C/225C (190C family). They are labelled protocol-compatible and are not tested on hardware.
- Saved memory:
  - On the command line: `metrideck fluke memory list` and `metrideck fluke memory recall N`.
  - In the panel: **Scan** and **Recall & capture**. It asks first and backs up the meter's setup. It captures live under the recalled setup, and only the inputs that setup has on.
- `metrideck --demo` adds a simulated Fluke 199C and OpenLCR beside the Hantek and the Fluke 123.

**Fluke 190-202 (2-channel Series II, hardware-verified on `V11.46`)**

- Full remote setup decode and control (`setup_map_190.py`) covering channel A/B ranges, position, coupling, bandwidth, probe, timebase, trigger type/position/source/level/slope/mode, acquisition depth, display mode, and cursors.
- Sample-size / acquisition depth switcher (**Depth** dropdown in the panel and `metrideck fluke samples` on the CLI): `300 pts (Glitch detect)`, `3k / 10k pts (Normal 16-bit)`, and `3k / 10k pts (Smooth 16-bit)`.
- Continuous **Live** waveform streaming (`L` shortcut) with **Save current frame** and cached `QS` setup reuse (~1.8 s/frame dual-channel on `COM3`).
- Dedicated 4 mm **DMM** input plumbed into the Meters watch deck, `MetersPage`, and `FlukePanel` Meter view (all 11 functions, Relative mode, and current clamp probes), with automatic return to Scope mode when selecting `R1`–`R4`.
- Scope replay and cursor control via CLI and Python API.

**Waveforms redesign (Scope-First Canvas)**

- Replaced the Waveforms left sidebar with a compact horizontal top instrument pill strip (`All instruments`, live status dots per scope, cross-tab meter jumps `↗`, and `+ Add instrument…`).
- Moved scope controls into a collapsible right-hand inspector (**Hide controls** / **Show controls**) with elevated channel-accent cards (`CH1`–`CH4`, `Generator`) and a modern dark/light theme stylesheet (`desk_stylesheet`).
- Added a colored per-channel quick-stats bar (`Vpp · V rms · Freq`) and elevated rounded footer card to `WaveformView`, plus rounded lane cards and a compact **Capture all** header in `BenchView`.
- Unified Fluke 190-202 controls with Hantek's channel/trigger card layout (`A`, `B` with `Bandwidth`, and `Timebase and trigger` with `Trigger mode` shown immediately at startup) and replaced spreadsheet-style readings/settings tables with borderless option-pill cards.

**OpenLCR (FNIRSI LC1020E)**

- A USB-CDC driver reached through the MetriDeck service, and a simulated `FakeLCR`.
- `metrideck lcr` commands:
  - `info`, `measure`, `watch` and `screen` (BMP).
  - `set`, which reads every setting back and warns about any the meter changed.
  - `sweep` (100 Hz – 100 kHz), which puts the meter's settings back when it ends.
  - `batch` and `export`.
- The OpenLCR panel has:
  - A live readout and the meter's settings.
  - Frequency sweeps with a log-frequency chart.
  - Component batches with nominal, tolerance and PASS/FAIL, run with **Record Part** or **Auto-Stab** (records a part once its reading is stable).
  - **Save to Library** and **Export .xlsx**.
- **Report** includes OpenLCR sweeps (log-X charts) and component batches (PASS/FAIL tables).

**Logging and correlation**

- Correlation triggers (`>`, `<`, `outside`) bookmark log rows in `.events.jsonl` and/or take synchronized scope captures into the log's Library group. Use `metrideck log --trigger` or the Log tab's **Correlation triggers**. Report includes the correlated logs.
- Apache Parquet export: `metrideck log --parquet`, or **Export Parquet…** in the Log tab. Install with `pip install "metrideck[parquet]"`.
- **Capture all** captures every instrument in parallel. The manifest keeps the bench order.

### Fixed

- The app could crash when a Fluke result reached the Meters page: the page rebuilt its tiles on the meter's worker thread. Results now reach the page on the GUI thread.
- 199C:
  - The way out of AUTO no longer reads register 15 first. The 199C answers `QS 15` with its live setup, so that check refused a way out that worked.
  - The memory list no longer shows the live setup as a register's contents, and `metrideck fluke setup show --register N` warns that it is the live setup.
  - The settings now name every reading kind the picker writes. Hz used to show as "unknown".
- Recall & capture:
  - It no longer fails when the recalled setup has an input off: the meter refused that input's trace and nothing was saved.
  - A capture that fails after the recall now says that the meter has the recalled setup, and where the backup of the old one is.
- A meter's refusal notice clears when its panel gives it another setup (Recall setup, Recall & capture, Load setup, Default setup).
- The scope service's own windows (Show clients, Stop service) now carry the MetriDeck icon, as the desktop app's do. The tray icon stays the status dot.
- The icon's 256 px image, which Windows shows in large icon views and on high-DPI screens, now matches the smaller sizes. It was drawn differently and had jagged edges; it is now the 128 px image enlarged.
- A failed scope poll for the Meters tab's Hantek tiles is now said in the deck's notice and the status bar, named as the Hantek's. It used to show in the status bar as a bare scope error, could be taken as a failed Waveforms settings read, and wasn't said again after Live All was paused and resumed.
- OpenLCR:
  - After an exchange that failed partway, the link resyncs with `*IDN?`, so a late reply is no longer read as the next answer.
  - `lcr set` and `lcr sweep` hold the meter for the whole command.
  - A sweep's settings restore is best effort, bias last, and never hides the sweep's own error.
- Auto-Stab now turns off only when its own batch run ends.
- Custom tiles for an instrument not listed yet are kept and saved.
- A log's scheduled waveforms come from its first column that can capture.
- The light theme stays light on a dark Windows desktop.
- The Fluke and OpenLCR workbenches scroll instead of squashing when the Meters workbench is dragged short.

### Verified on the bench

The Fluke 190-202 (firmware `V11.46`, COM3) was verified on hardware across capture, remote setup writes, depth switching, Live streaming, replay/cursors, and dedicated 4 mm DMM readings.

The Fluke 199C (firmware `V08.04`, COM6) was checked through the desktop app on 2026-12-14. Details are in the [hardware notes](hardware-notes.md#bench-run-2026-12-14-desktop-app).

- **Reading change with AUTO off:** R1 to A · Hz. It was written, read back and shown.
- **Reading change with AUTO on:** the app recalled register 15, AUTO went off, and only the reading and AUTO changed. The ranges AUTO had chosen were kept.
- **A refused change:** handled on the GUI thread without a crash, and the tile went back to the meter's reading.
- **Recall & capture of register 15:** the backup was saved and the setup recalled. That setup had B off, so the meter refused B's trace. The fix, which captures only the inputs that are on, has been tested on the simulator, not yet on the bench.
- The meter was left as found.

### Known limitations and open items

- **Not yet checked on the bench:** LC1020E Auto-Stab, in particular that it stays on through another job, such as a screenshot, finishing.
- **199C:**
  - Of the reading writes, only R1 A · Hz has been sent from a PC on the bench. Reading 2, input B and the other kinds come from front-panel observation.
  - `QS n` answers the live setup, so a register's contents can't be read.
- **On the command line:**
  - `fluke set` still refuses while a 199C is in AUTO. The desktop app leaves AUTO by itself.
  - `fluke memory recall` doesn't back up the meter's setup first. The desktop's Recall & capture does.
- **Not yet in this release:** a keypress or footswitch trigger for component batches. Use **Record Part**, **Auto-Stab** or `lcr batch --manual`.
- **Untested models:**
  - The Fluke 124/125 and 192C/196C/215C/225C are protocol-compatible only.
  - The 4-channel Fluke 190 Series II (`fluke190`) runs on the simulator only; the 2-channel `fluke190-2ch` (`190-202`, `V11.46`) is hardware-verified.
  - The Fluke 123's setup recall (`RS`) has no hardware test.

For releases up to `v0.2.0`, see the GitHub release pages.
