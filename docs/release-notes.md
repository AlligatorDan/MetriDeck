# MetriDeck release notes

## Unreleased — Test plans on real instruments, and bug fixes

Everything here was tested with simulators and sample files only, not on a real instrument.

### Before you update

- **Description files of I/O boards:** the `tolerance` of an output may be a quarter of its range at most. A file with more is refused, and names the limit ([#91](https://github.com/AlligatorDan/MetriDeck/issues/91)).
- **Profiles of supplies with several channels:** the commands that set and read voltage and current must contain `{ch}`, as those that switch the output already had to. A profile without it is refused when it is loaded ([#89](https://github.com/AlligatorDan/MetriDeck/issues/89)).
- **`metrideck lcr batch`:** `--sec-max` and `--sec-min` need `--sec-param` ([#87](https://github.com/AlligatorDan/MetriDeck/issues/87)).
- **`metrideck instruments remove` in scripts:** it refuses an I/O board that it has no contact with and that may still have something on. Add `--yes` to remove it all the same ([#31](https://github.com/AlligatorDan/MetriDeck/issues/31)).
- **Python:** `apply_output(on=...)` and `apply_input(on=...)` take only `True`, `False` or `None`. Text such as `"off"`, which used to switch the output **on**, is a `ValueError` there. `set_output` and `set_input` switch on only for what equals `True` ([#90](https://github.com/AlligatorDan/MetriDeck/issues/90)).
- **Scripts that measure or capture with a LAN scope:** `measure --enable` switches a channel that was off back off when it ends ([#72](https://github.com/AlligatorDan/MetriDeck/issues/72)), and a clipped signal has no voltage values any more ([#71](https://github.com/AlligatorDan/MetriDeck/issues/71)).
- **A simulated test plan whose supply trips** ends as `ERROR`, not as `FAIL` or even `PASS`: see below.
- **`run_plan` in Python** without `fake=True` used to be refused. Now it is a real run, and it does not ask. Under `pytest --metrideck-fake` every plan is simulated.

### New

- **Test plans run on real instruments:** `metrideck run plan.yaml --uut SN-001`. It says what it will switch, on which instrument and with which highest values, names models that nobody has tested with MetriDeck, and asks once (`--yes` leaves that out). The instruments belong to the run while it lasts, captures go into the Library, and everything goes through the MetriDeck service, which switches off what a run that was killed had on. **Not checked on a real bench yet** ([guide](guides/test-plans.md#on-your-instruments)).
- A run notices within about a second when something it has on goes off by itself, such as a supply in over-current or a generator that somebody switches off. It ends as `ERROR`. Before, such a run could pass if nothing read that instrument.
- Ctrl-C and guards break off a capture that waits for its trigger.
- A guard that is not read for 10 s trips, and the record has the longest time between two readings.

### New: Safe State within reach

- **Ctrl+F12** is **Safe State** in every window of MetriDeck, also while a question is open or a file is chosen.
- The menu of the service's tray icon has **Safe State: switch everything off**, for when MetriDeck is closed or behind another program. Enable the instruments again in MetriDeck or on the command line.
- While a file or folder is chosen, the **Safe State** button stays within reach (K57). For that, MetriDeck uses a file window of its own as soon as the instrument list has a supply, a load or an I/O board. Without one, the window of the system stays.
- Beside the button stands how many outputs are on or may be on. Point at it to see which, click it to go there.

### New: reports of test runs

- `metrideck run` writes a `report.html` into the folder of the run: one file with the verdict, what went wrong, all readings with their limits, and charts of sweeps and captures. A browser prints it or saves it as a PDF. `--report failed` or `never` changes when, and `--excel` adds a workbook.
- `metrideck report` takes test runs, too, by name or folder, and makes their reports again. `metrideck report --list` shows them.

### Fixed: supplies, loads and I/O boards

- An OFF or Safe State that could not be confirmed is said for as long as it is not, in `metrideck status`, `psu status`, `load status` and the desktop panel. Before, the next reading took the warning away ([#48](https://github.com/AlligatorDan/MetriDeck/issues/48)).
- Setting a value with more decimals than the instrument takes a second time, such as 5/3 A, no longer makes the next ON fail ([#76](https://github.com/AlligatorDan/MetriDeck/issues/76)).
- On Linux, `kill`, a shutdown and a closed terminal stop the service in order, so whatever programs had on is switched off ([#92](https://github.com/AlligatorDan/MetriDeck/issues/92)).
- `metrideck status` names outputs of I/O boards that may still be on also when no service runs ([#26](https://github.com/AlligatorDan/MetriDeck/issues/26)).
- If the record of what may still be on is damaged, every supply, load and I/O board in the instrument list is locked until somebody enables it again. Before, the lock of a Safe State was lost with the record ([#22](https://github.com/AlligatorDan/MetriDeck/issues/22)).
- MetriDeck asks before an I/O board is removed that it has no contact with and that may still have something on ([#31](https://github.com/AlligatorDan/MetriDeck/issues/31)).
- After **No** to the question about live outputs, closing MetriDeck looks once more, and asks again if a script has switched something else on meanwhile ([#12](https://github.com/AlligatorDan/MetriDeck/issues/12)).
- A late answer of a board without `identify` is no longer taken for the value of another input ([#77](https://github.com/AlligatorDan/MetriDeck/issues/77)).
- The result of a Safe State says what an output really reads, not only the safe value ([#91](https://github.com/AlligatorDan/MetriDeck/issues/91)).
- A Safe State no longer misses a board whose changed description file is being taken over at that moment ([#35](https://github.com/AlligatorDan/MetriDeck/issues/35)).
- A mistake in the description file of a board no longer keeps `metrideck io status`, `read`, `errors`, `safe` and `rearm` from working, unless the service was started after the mistake ([#34](https://github.com/AlligatorDan/MetriDeck/issues/34)).
- `metrideck io status` of a board that does not answer takes about 10 s, not 20 s ([#32](https://github.com/AlligatorDan/MetriDeck/issues/32)).

### Fixed: oscilloscopes, analysis and import

- The Hantek can be used again after its USB connection was lost. The service used to go on with the dead connection ([#64](https://github.com/AlligatorDan/MetriDeck/issues/64)).
- Captures of Siglent, Rigol and Hantek 2C/2D scopes know when a signal is clipped. The limits come from the sample formats and have not been checked on a real scope ([#71](https://github.com/AlligatorDan/MetriDeck/issues/71)). A math channel of a clipped signal counts as clipped too ([#78](https://github.com/AlligatorDan/MetriDeck/issues/78)), and a report marks clipped channels next to their key numbers ([#79](https://github.com/AlligatorDan/MetriDeck/issues/79)).
- **Live** with a Hantek 2C/2D handheld shows about 20 captures a second instead of one or two. With the new **Remote mode** box it gets up to about 60, and the instrument does not draw its own traces meanwhile. Tested in the simulator of the firmware's author, not yet on an instrument.
- **Live** with a Siglent or Rigol scope asks for the next capture as soon as the scope is ready, instead of twice a second at most, and reads all settings only once a second or when the capture shows a change. Tested with MetriDeck's simulators only.
- A reading of an SCPI multimeter, a supply or a load that takes longer than a second no longer costs the next one its turn in the desktop.
- A program that uses one scope connection from several threads, as the desktop does, is no longer told "lost the scope lock" when one thread is through just before another takes over. Nothing had been lost.
- `capture` and `measure` with a LAN scope say when the scope is stopped and its record is old ([#86](https://github.com/AlligatorDan/MetriDeck/issues/86)).
- A check refuses a single shot that was taken before V/div or the offset was changed ([#70](https://github.com/AlligatorDan/MetriDeck/issues/70)).
- CSV import keeps units that it does not know, such as `value_J` or `speed (m/s)`, and no longer reads them as volts ([#80](https://github.com/AlligatorDan/MetriDeck/issues/80)).
- The histogram of a 32-bit record no longer asks for many GB of memory ([#93](https://github.com/AlligatorDan/MetriDeck/issues/93)).

### Fixed: desktop

- Tiles of Fluke and OpenLCR meters and of the Hantek are marked as old when their readings stop ([#65](https://github.com/AlligatorDan/MetriDeck/issues/65), [#96](https://github.com/AlligatorDan/MetriDeck/issues/96)).
- Zooming into a deep capture shows its real samples ([#81](https://github.com/AlligatorDan/MetriDeck/issues/81)), the footer gives the right Vpp for a record of minimum and maximum pairs ([#83](https://github.com/AlligatorDan/MetriDeck/issues/83)), and **Fit signals** works for signals of a few millivolts ([#94](https://github.com/AlligatorDan/MetriDeck/issues/94)).
- **Analyse** keeps the capture and shows the result if the list of captures is read again at the very moment a run saves its result. Before, the plot could go blank.
- **Ctrl+E** in the Report tab waits for the list of captures, so none is left out ([#82](https://github.com/AlligatorDan/MetriDeck/issues/82)).
- The page of a LAN scope reads the settings of the scope when it opens, instead of showing made-up ones ([#95](https://github.com/AlligatorDan/MetriDeck/issues/95)).
- Live readings of a Fluke no longer overwrite a setting while it is being typed ([#84](https://github.com/AlligatorDan/MetriDeck/issues/84)), and its function box goes back when a change fails ([#97](https://github.com/AlligatorDan/MetriDeck/issues/97)).
- The limits of an LCR batch cannot be edited while Auto-Stab runs, as a change had no effect ([#74](https://github.com/AlligatorDan/MetriDeck/issues/74)).

- **Math channels** with a Siglent, Rigol or Hantek 2C/2D scope are kept for that scope and saved with its captures, as with the Hantek DSO2D15. Before, they were gone when the page was closed, and no capture had them.
- A math channel in another unit than the input on the left axis, such as watts beside volts, has an axis of its own. Before, both shared one, and the smaller of the two could be a flat line.
- The minimum, average and maximum on a tile of **Meters** are those of all readings since **Reset stats**, not only of the last 60. The two ways to draw the trend line are called **Fit** and **Zero** now, instead of **Rel** and **Abs**.
- The plot of an LCR sweep has an axis for each of the two quantities.
- The **Library** lists saved LCR sweeps and batches, and their times are local time, not UTC, there and in **Report**.
- **Show in folder**, and opening a log or a report, work on Linux and macOS too. Tested without such a desktop.
- With PySide6 6.10.2 to 6.11.1, MetriDeck might crash some time after an instrument was closed whose connection had never started. Seen in the tests only.

### Fixed: command line and test plans

- `metrideck lcr batch` keeps the parts it has measured when it is stopped or the meter is lost ([#73](https://github.com/AlligatorDan/MetriDeck/issues/73)).
- `metrideck fluke` without `-i` checks its arguments against the meter it will reach ([#75](https://github.com/AlligatorDan/MetriDeck/issues/75)), and a failed change of the multimeter mode names the backup and how far it got ([#88](https://github.com/AlligatorDan/MetriDeck/issues/88)).
- `metrideck run` on Windows no longer loses its result, and the JUnit file, over an ohm sign in a pipe ([#66](https://github.com/AlligatorDan/MetriDeck/issues/66)).
- In a test plan, a `wait_until` that is not met in the teardown is no PASS any more ([#67](https://github.com/AlligatorDan/MetriDeck/issues/67)), no reading is taken from a stopped Hantek ([#69](https://github.com/AlligatorDan/MetriDeck/issues/69)), and the run record says what a Safe State could not switch off ([#68](https://github.com/AlligatorDan/MetriDeck/issues/68)).
- An Emergency Abort while the instruments of a run are being closed is waited for, and is in the result ([#99](https://github.com/AlligatorDan/MetriDeck/issues/99)).
- A simulation file that tries to ramp an output of a board is refused by the check, instead of ending the run ([#85](https://github.com/AlligatorDan/MetriDeck/issues/85)).
- In a simulated run, a guard no longer trips 10 s late if an I/O board stops answering at just the wrong moment.

## v0.6.0 — Test plans on simulators, reports without the desktop, and the Hantek 2C/2D handhelds

Built on `v0.5.2`. The first part of [Phase 4](https://github.com/AlligatorDan/MetriDeck/blob/v0.6.0/docs/metrideck-strategic-roadmap.md); the rest follows as `v0.6.x`.

**Hardware verification status:** nothing new in this version has been checked on a real instrument. It was tested with simulators and sample files, and the Hantek handhelds with the real firmware in its author's simulator. The [known issues](https://github.com/AlligatorDan/MetriDeck/blob/v0.6.0/docs/known-issues.md#not-checked-on-a-real-instrument) list what is still open.

### Before you update

- **Scripts that import from `metrideck.desk`:** `library`, `report`, `analyses`, `math_channels` and `trash` are in `metrideck.records` now, and `config`, `colours` and `quantities` directly in `metrideck`. The old names are gone.

### New

- **`metrideck report`** makes an Excel report of any saved capture, LCR sweep, LCR batch or log, without the desktop app ([guide](https://github.com/AlligatorDan/MetriDeck/blob/v0.6.0/docs/guides/cli-and-python-api.md#reports-of-saved-records)). Until now only the Report tab could, except for a sweep or batch just taken.
- **Hantek 2C42, 2C72, 2D42 and 2D72 handhelds with the open firmware [hantek2xx2-fw](https://github.com/anarsoul/hantek2xx2-fw)** (`hantek-2xx2`): captures, measurements and the multimeter, in the desktop, from the command line, in logs and from Python. The instrument is an oscilloscope or a multimeter, one at a time: live readings and logs never switch it, only **Switch to multimeter** in **Meters** does. The generator is not controlled ([guide](https://github.com/AlligatorDan/MetriDeck/blob/v0.6.0/docs/guides/cli-and-python-api.md#hantek-2c2d-handhelds-with-hantek2xx2-fw)). **Untested on a real instrument:** it was checked with the real firmware `v0.1.0` in its author's simulator only. If you own one, a [hardware verification report](https://github.com/AlligatorDan/MetriDeck/issues/new?template=hardware_verification.yml) is welcome.
- **Test plans, on simulators so far:** `metrideck run plan.yaml --fake` carries out a board test written in YAML: supplies, loads, the generator, I/O boards, scope captures, readings with limits, sweeps over a list of values. The whole plan is checked before anything is switched, and `--check` does only that, also with your own instruments. However a run ends, what it has switched on is switched off again, or it says what may still be on. Each run leaves a folder with its result and a journal; `--json` and `--junit FILE` are for CI. Running a plan on real instruments, and the guards of a plan, are not possible yet, and until they are, the format of the file can still change.
- **Profiles for the Kiprim DC310S supply and the OWON OEL3015 load**. Their commands come from programs of people who own these or related models. Tested on simulators only so far.

### Fixed

- **`open_instrument` in Python opens every model.** For the Hantek DSO2D15 it failed with an `AttributeError`, Fluke ScopeMeters could not be opened with it at all, and an OpenLCR with a name of its own in the instrument list was treated as one called `openlcr`.
- **Siglent and Rigol pages in the desktop show what the scope is set to.** After **Auto**, a capture, or a change of the probe, V/div or a channel, the fields follow the scope. If it refuses a choice, the list or tick box goes back. Error messages name the scope once, not twice.

## v0.5.2 — Current versions, and the known issues that could spoil a result

Built on `v0.5.1`. A maintenance release without new features. It brings Python and all packages up to date, and fixes what a second review found: checks that passed by mistake, numbers under the wrong name or unit, and things that went missing without a word. The [known issues](https://github.com/AlligatorDan/MetriDeck/blob/v0.5.2/docs/known-issues.md) list what is left.

**Hardware verification status:** On 2026-12-29 these were checked on the real instruments:

- **Fluke 190-202** (`V11.46`): `set_dmm()` with all functions and current probes, and `exit_dmm()`.
- **Fluke 199C** (`V08.04`): changing the settings, leaving AUTO, and the alarm when the meter falls back into full AUTO.
- **STM32 Nucleo-F446RE** as an I/O board, by USB readback without a load.

Everything else in this version was tested with simulators, sample files and recordings from real meters only. That includes the changes for the Hantek and its generator, the LAN scopes, and supplies and loads. The [hardware notes](https://github.com/AlligatorDan/MetriDeck/blob/v0.5.2/docs/hardware-notes.md) say what was seen.

### Before you update

- **Stop the old service:** close MetriDeck and your scripts, update, then run `metrideck service --stop`.
- **Python 3.12 to 3.15.** On Python 3.10 and 3.11, `pip` goes on installing `v0.5.1`. On 3.15 the `[hdf5]` extra cannot be installed yet, as `h5py` has no package for it.
- **The desktop needs PySide6 6.10.2 and pyqtgraph 0.14 or newer.** Older ones could crash or not draw a capture, and `pip` did not know that. It updates them now.
- **Rise and fall times can differ from before.** They are now measured between the two levels at which the signal rests, as an oscilloscope does. Overshoot and noise spikes no longer count.
- **Scripts and tests that used to pass can now fail:**
  - `metrideck lcr batch` ends with exit code 1 if a part did not pass (also one that was open);
  - errors that ended with exit code 1 now end with 2, for example an unknown name in `measure`. 1 only means that a check failed;
  - a channel that is off is refused by the LAN scopes. It used to give an old or empty record;
  - a search or check with a level too close to the top or bottom of the signal raises `UnusableSignal`. It could never find anything;
  - `--metrideck-fake` refuses a name that is not in the instrument list. It used to give the test a simulated Fluke 123;
  - a test fails if the scope did not take its old settings back afterwards;
  - `measure` and `check` refuse `--computed` on a LAN scope, and so does `capture` with `--wait`. Both were ignored.
- **The generator of the Hantek goes off when a program that used it dies** or loses its connection to the service. It stays on if the program ends normally.

### Checks that passed by mistake

- **Runts:** the last one in a record was missed if the record ended inside the next pulse.
- **LCR batch:** a limit that is `nan` or infinite is refused. **Sec Max** says which value it is for, and a part without that value fails. **Clear** while a part is being recorded no longer leaves an old PASS standing.
- **LAN scopes:** a fast capture says whether the scope really triggered. `fresh` and `triggered` used to be `True` in any case. A capture and its settings now belong together, as no other program can change the scope in between.
- **Safe State of supplies:** "confirmed" comes from the last look at the outputs, not from the one before. A second **Enable again** no longer shows a supply or load as locked for a moment while another program is using it.

### Imports say what they did

- **Two columns with the same channel number** are both kept, and a note says which number the second one got.
- **Units that MetriDeck does not know,** such as `mbar`, stay with the values. They used to become volts.
- **Digital channels, further frames and anything else that is left out** is named. The notes are in the answer of `metrideck import`, in the message of the Library, and with the capture.
- **CSV files of `metrideck fluke capture --csv`** and reports with minimum and maximum can be imported.
- Rows without a time are refused, and a Siglent file with a wrong length is no longer read beyond its samples.

### Instruments

- **Generator:** it goes off before new settings are written with `--off`, and while `preserved()` puts its old settings back. The desktop shows its real state after a change that failed, and asks before it closes while the generator is on.
- **LAN scopes in the desktop:** the fields take `500 mV` and `500 us`, **Ask to release** and **Override** act on the right scope, a frame of Live is saved with its own settings, and slope, probe and depth are shown as they are.
- **SCPI meters:** "9.91E37 mV" is no reading, and after a change of the function the old value no longer stands under the new name.
- **Fluke:** `set_dmm()`, `exit_dmm()` and `set_settings()` check everything they set, `5 MV` is no longer taken for 5 mV, and Live shows a new unit at once after a change at the meter.
- **Hantek:** a data packet that is missing or comes twice is an error. It used to be filled with zeros.

### Desktop, reports and logs

- **The Safe State button can be reached while a question is open.** Only the windows for choosing a file or folder still cover it.
- **New questions:** before a changed limit or nominal value starts a new LCR batch, and when a supply or load that may be on is removed from the instrument list.
- **Settings:** a damaged settings file is set aside as `metrideck.damaged.json` and named at the start. It used to be replaced without a word. Two windows no longer overwrite each other's changes.
- **Reports** use the true minimum and maximum of a capture, and the CSV has columns for them. Small values are printed with a prefix, the trigger is in the setup table again, and damaged settings files are named.
- **Analyse** warns of a clipped signal. The plot draws the trigger level of LAN scopes.
- **Logs** journal the unit that a SCPI meter sent with its readings, or that nobody knows it.
- Closing no longer freezes the window when the connection to the scope is stuck, and a listing of the Library can no longer start after the window has closed.

### Command line, I/O boards and simulators

- `metrideck instruments add` takes the Linux ports `/dev/serial0`, `/dev/pts/...` and `/dev/rfcomm...`.
- An OFF to an I/O board no longer waits for a disk that hangs. An input that was never read says so, a description file that was deleted is reported, and **Stop** in **Check board…** keeps the problems found so far.
- `tools/bench_outputs.py`, the bench test for supplies and loads, works in a virtual environment on Windows. It used to say that the service did not start.
- The simulated instruments do not answer a query that they do not know, so a misspelt command fails in the test and not on the bench.

### Known limitations

- Those of [v0.5.0](#v050--io-boards-one-safe-state-for-the-whole-bench-and-two-new-tabs) still hold, except for the one about **Delete capture** and other questions that covered the Safe State button.

## v0.5.1 — No wrong numbers without a word

Built on `v0.5.0`. A maintenance release without new features: we went through the code for places where MetriDeck gives a wrong number, or lets a check pass, without saying so. Those with a small fix are fixed here, and the others are in the [known issues](https://github.com/AlligatorDan/MetriDeck/blob/v0.5.1/docs/known-issues.md). Where MetriDeck cannot know what is right, it now refuses and says why.

**Hardware verification status:** The FNIRSI LC1020E was checked with OpenLCR `v1.1.2` on 2026-12-28: driver, CLI, and **Auto-Stab** in the desktop ([what was seen](https://github.com/AlligatorDan/MetriDeck/blob/v0.5.1/docs/hardware-notes.md#fnirsi-lc1020e-with-openlcr-v112)). Everything else in this version was tested with simulators and sample files only.

### Before you update

- **Stop the old service:** close MetriDeck and your scripts, update, then run `metrideck service --stop`.
- **Python 3.10 to 3.14.** This is the last version for Python 3.10: the next version, `v0.5.2`, needs 3.12.
- **Scripts and tests that used to pass can now fail,** where the result meant nothing:
  - a limit that is NaN raises `ValueError`; the check used to pass;
  - `period_outliers` raises `UnusableSignal` if the record has no complete cycle;
  - `thd()` and harmonics raise `ValueError` if the record has too few cycles, or no harmonic lies below half the sample rate;
  - an LCR batch no longer passes a part on a reading that the meter calls unstable, held, or out of range;
  - `--metrideck-fake` refuses a registered instrument that has no simulator. It used to give the test a simulated Fluke 123.
- **Your own YAML files** are refused if they have the same key twice in one table, `on` or `yes` as a limit, or `scale`/`offset` on a voltage, current or level that is set. For I/O boards also: a number with a colon (YAML reads `10:00` as 600), and a fault value of an input that lies inside its `min` and `max`.

### Fixed: imports

- **CSV headings:** `t (ms),CH2 (mA)` was imported as CH1 in volts and seconds, so 10 mA became 10 V. MetriDeck now knows many more headings for time and units, and refuses a time unit that it does not know, also without brackets (`Time_hours`).
- **Missing and repeated rows:** `0, 1, 2, 4, 5` was imported as five even samples at a wrong rate. A missing row is now a gap, and a repeated one is refused. The same holds for the `X` sequence of a Rigol CSV.
- **Rows without a reading** at the start of a file keep their place, so the capture no longer starts late.
- **Semicolons or tabs with a decimal comma** are told apart from commas between columns, also in files with a footer.
- **Binary files** of Siglent, LeCroy, Rigol and Tektronix whose lengths contradict each other are refused, and so are records that are not a voltage or current over time.

### Fixed: instruments

- **Replies of SCPI meters and LAN scopes** are read with their unit: `5.12 mV` is no longer 5.12 V, and `CH2:SCAL 0.5` no longer 2. An error message, an empty reply or two values where one is expected is an error, not a reading.
- **Waveforms from LAN scopes:** an error message in place of the samples, a block with a wrong length, or half a 16-bit sample is refused. It used to be shown as a voltage.
- **Late replies:** a timeout could make the service give a late answer to the next question of another program.
- **Modbus RTU:** a late refusal of an earlier command could count as the refusal of the current one, which MetriDeck then called not done. And a late answer could count as the answer to `identify`.
- **LC1020E:** `--bias-from` leaves an automatic bias on AUTO, the warning about a lower test level also comes when the bias causes it, and `lcr batch --unit uF` works.
- **LC1020E batches in the desktop** can check parts in pF, nF, µF, µH, mH, kOhm and MOhm. Until now a capacitor below 1 µF could not be entered and always failed. A nominal value of 0, or a unit that the meter does not have, is refused.
- **LC1020E with "Stream readings" on:** rows that the meter sends by itself are no longer taken for the answer to a command.

### Fixed: logs, analysis and reports

- **Logs** journal what an LCR meter measures and in which unit, mark readings that are not stable, and take the unit of a SCPI meter from its file. A reading that is not a finite number is an error in the journal. The time of a row is from before the instruments are asked.
- **Saved captures:** a CSV has full precision, and `Capture.save` leaves no half-written file behind.
- **Reports and Library:** channels in amperes no longer show volts in the setup table, a sweep that goes from capacitance to inductance no longer mixes both in one column and one curve, and a damaged LCR file is named. It used to be left out, or stopped the report.
- **Meters:** minimum, average and maximum start again when the unit changes.

### Fixed: service and demo

- **`metrideck service --stop`** no longer hangs on the service of a demo, and the demo can no longer start a real service beside its simulated one.
- On Linux, only you can read the file with the key of the service.

### Known limitations

- Those of [v0.5.0](#v050--io-boards-one-safe-state-for-the-whole-bench-and-two-new-tabs) still hold.
- What was found and not fixed is new in the [known issues](https://github.com/AlligatorDan/MetriDeck/blob/v0.5.1/docs/known-issues.md) as K58 to K69.

## v0.5.0 — I/O boards, one Safe State for the whole bench, and two new tabs

Built on `v0.4.0`. MetriDeck now controls relays, fans, probes and switches on custom microcontroller/Pi boards and Modbus RTU/TCP modules under the same single-controller and Safe State rules as power supplies and electronic loads, adds dedicated **Supplies & Loads** and **I/O** tabs with a live terminal and Modbus register inspector, and adds a bench-wide **Safe State** button and `metrideck safe` command.

**Hardware verification status:** The CLI and service were checked on a USB-only Arduino Mega 2560 (text and Modbus RTU) and STM32 Nucleo-F446RE (text) on 2026-12-26. Both reported their safe values after four seconds of silence. External loads, desktop hardware controls, the Raspberry Pi Zero, power supplies and electronic loads remain simulator-tested only. See the [bench results](https://github.com/AlligatorDan/MetriDeck/blob/v0.5.0/docs/guides/bench-io.md#checked-on-the-bench). Software cannot guarantee that an output is off: use a hardware cut-off for anything that could cause harm.

### Before you update

- **Stop the old service:** close MetriDeck and your scripts, update, then run `metrideck service --stop`. (If you used `METRIDECK_SERVICE_EXTRA_ARGS=--no-tray` as a `v0.4.0` workaround for the tray crash fixed below, you can remove it after updating.)
- **Serial I/O boards need `pyserial`:** install with `pip install "metrideck[io]"` (or `pip install "metrideck[gui,io]"` for the desktop app). Network/TCP boards need nothing extra.
- **Tab shortcuts shifted:** `Ctrl+3` is now **Supplies & Loads**, `Ctrl+4` is **I/O**, and `Ctrl+5` is **Log**.

### New

- **Relays, fans, probes and switches on your own board.** An Arduino, an STM32, a Raspberry Pi or anything else that answers lines of text over USB, serial or the network, with firmware you write yourself. A small YAML file says what to send, how to read the answer, and which value of each output is safe. See [I/O boards](https://github.com/AlligatorDan/MetriDeck/blob/v0.5.0/docs/guides/bench-io.md).
- **Modbus RTU and TCP modules** in the same way: you give the connection, the device id and the addresses, and MetriDeck does the rest and says in plain words what went wrong. Several modules on one cable are one board. `min_poll_ms` is for modules that cannot be asked often: the shortest time between two messages to one, 100 ms unless you say otherwise.
- **The rules of supplies and loads hold for these boards, too:** only through the service, one program in control of the whole board, everything back at its safe value when a script crashes, and a Safe State that stays locked until somebody runs `metrideck io rearm`.
- **Loss of contact:** after `timeout_s` (2 s unless you say otherwise) everything is to be safe. If the board has a timer for that, MetriDeck keeps it going and `io check` tests it. If not, MetriDeck always says "Stays on if this PC fails".
- **`metrideck io status|set|read|run|safe|rearm|errors|check|try`,** `open_instrument("fixture")` in Python, and `instrument("fixture")` in `pytest`. Every file gives a simulated board for `--fake`. `metrideck status` shows who controls each board and what is not at its safe value.
- **`metrideck safe`,** and `metrideck.bench_safe_state()`: every supply, load and fan off at once, and the relays after them, 2 s later at the latest ([order and limits](https://github.com/AlligatorDan/MetriDeck/blob/v0.5.0/docs/guides/bench-io.md#one-safe-state-for-the-whole-bench)).
- **An I/O tab in the desktop (`Ctrl+4`)** for checking a setup and finding faults: switches, input fields and readouts for one board at a time, buttons for its commands, and **Check board…** for testing the finished board. Beside them a terminal shows every message and sends what you type; for a Modbus module it reads and writes registers. **Open a port…** does the same without a description file. See [Desktop Supplies, I/O & Safe State](https://github.com/AlligatorDan/MetriDeck/blob/v0.5.0/docs/guides/desktop-supplies-io-and-safe-state.md) and [In the desktop](https://github.com/AlligatorDan/MetriDeck/blob/v0.5.0/docs/guides/bench-io.md#in-the-desktop).
- **A Supplies & Loads tab (`Ctrl+3`):** every supply and load on one page, with its controls and readouts. The panels are no longer in **Meters** (watch-deck tiles in **Meters** can still show their readings).
- **Wait for a script, or stop it:** if a script controls what you want to change, a popup asks whether to wait or to stop it. A stopped script has everything it had on switched off, supplies and loads first, and gets an error at its next command without killing its process.
- **A Safe State button** at the top right, on every tab: `metrideck safe` with one click, followed by a result window listing anything that may still be on and per-instrument **Enable again** buttons.
- **Supplies, loads and I/O boards in the Log (`Ctrl+5`),** in the desktop and with `metrideck log`. For the named values of a board there is a trigger of its own, `fixture:lid is open:bookmark`.
- **The demo** (`metrideck --demo`) includes a simulated supply, an electronic load, a text fixture board, a Modbus relay module, and a **Demo script** button to try **Wait / Stop the script** live.

### Changed

- **When a script fails,** its supplies and loads go off before the relays on its I/O boards, so that a relay does not open under load. The same holds for programs that still run when the service stops.
- **When the service stops, supplies and loads are switched off side by side** instead of one after the other. As before, one that a program left on on purpose stays on. I/O boards always go safe then, and a relay may open under load. So `metrideck service --stop` refuses while a supply or load would stay on and an I/O board is connected, and the tray icon asks first: run `metrideck safe` before, or insist with `--force`.
- **`metrideck instruments forget PORT_OR_ADDRESS [--model MODEL]`** clears the note that a supply, load or board may still be on, once you have looked. Until now, one that was no longer in the instrument list stayed on record for good.
- **Ask to release and Override** in the status bar are for scopes and meters only. For a supply, load or board the popup takes their place. `override()` stays in Python.

### Fixed

- **With a real supply, load or SCPI meter in the instrument list, the background service ended right after its start** if the desktop packages were installed (in `v0.4.0`). Every program then lost its connection. The tray icon did not know these models.
- A periodic waveform of a log (`--waveform-every`) is no longer lost when its first reading is from a supply, a load or a SCPI meter: the scope or ScopeMeter among its readings gives it.

### Known limitations

- **Older blocking dialogs** (such as **Delete capture**) hold up the **Safe State** button while open; dismiss the dialog or run `metrideck safe` in a terminal window. Popups from the new tabs do not block it.
- **Typed terminal lines bypass description-file limits**, and MetriDeck cannot make safe hardware that is not described in the file.
- **Modbus RTU serial lines carry no transaction IDs**, so replies arriving more than ten times `reply_timeout_ms` late can still be misread; set `reply_timeout_ms` for the slowest module on the cable.
- **Hardware checks open:** desktop tabs, bench-wide Safe State on real hardware, external loads/relays, timed cable/service cuts, Raspberry Pi Zero, supplies, and electronic loads have only run on simulators so far.

All known gaps are listed in [known issues](https://github.com/AlligatorDan/MetriDeck/blob/v0.5.0/docs/known-issues.md).

## v0.4.0 — Output control for power supplies and loads, and captures that are not lost

Built on `v0.3.1`. Power supplies and electronic loads now go through one output engine: it calls an output OFF only once the instrument has confirmed it, and switches off what a failed script left on. This version also fixes captures, logs and analysis results that could be lost or not shown, and imports that came in with the wrong scale or time.

**Tested with simulators and sample files only.** No power supply, electronic load, or Siglent or Rigol scope has been checked on the bench yet. Software cannot guarantee that an output is off: use a hardware cut-off for anything that could cause harm.

### Before you update

- **Stop the old service:** close MetriDeck and your scripts, update, then run `metrideck service --stop`. For supplies and loads, programs and services from before and after this version refuse each other.
- **Register each supply and load once:** `metrideck instruments add siglent-spd3303x --address tcp://192.168.1.50:5025`. It can no longer be opened directly or by its address alone. `fake=True` still gives a simulated one.
- **Scripts that leave an output on:** if a script crashes, is interrupted or never calls `close()`, the outputs it switched on are now switched off. A script that closes properly leaves them as they are. For a long unattended run, opt out with `options={"keep_outputs_on": True}` or `metrideck instruments add ... --option keep_outputs_on=true`.
- **Supplies and loads no longer have `preserved()`.** This is on purpose for now ([why](https://github.com/AlligatorDan/MetriDeck/blob/v0.4.0/docs/design/output-safety.md#deliberately-out-of-scope-preserved)): read a setting, change it, and set it back in a `finally`. Scopes keep `preserved()`.
- **Your own YAML profiles** for supplies and loads are refused, with a warning that names them, if they have no command to switch off, a `safe_state` other than `off`, no `idn_match`, limits under an unknown name, or no limit for one of the outputs or load modes. Lower-case load limits (`cc:`) used to be ignored and now apply.
- **CSV files whose time column is clearly uneven, or has an unknown unit in brackets, are refused.** They used to be imported with a wrong sample rate. Blank samples stay in their place as gaps.

### Changed: supplies and loads

The full rules are in [Outputs and safe state](https://github.com/AlligatorDan/MetriDeck/blob/v0.4.0/docs/guides/cli-and-python-api.md#outputs-and-safe-state).

- **One output engine in the MetriDeck service** is the only thing that talks to a supply or load. The desktop, the CLI and every script see the same state and follow the same rules. Raw commands that could change something are refused.
- **OFF means that the instrument said so,** twice in a row. An output that reads ON again within 3 s of a confirmed OFF is switched off again, also if somebody pressed ON at the front panel. What cannot be read is shown as UNKNOWN, never as OFF.
- **One program at a time is in control.** The first to change something keeps control until it closes. Others can read the instrument and switch it off, but get `ControlDenied` if they try to change anything. A program that lost control gets `ControlEnded` on its next change.
- **Override takes over only once what the other program had on is confirmed off.** Otherwise the panel says "NOT taken from …" and names the output to look at.
- **`metrideck psu off` is an ordinary OFF,** for one output (`--channel`) or for all of them. Use `metrideck psu safe` for a Safe State.
- **An ON goes out only at the settings it was decided on.** If a setting or the state has changed meanwhile, nothing is switched on (`StaleDecision`). The panel's **Output ON** and **Input ON** send what their boxes show; scripts can pass `expect_volts`, `expect_amps` or `expect_level`.
- **An output stays on after a script only if the script was told that it is on.** An ON whose answer was lost or came too late is switched off when the script ends.
- **An OFF that could not be delivered goes out by itself** once the instrument can be reached again, for example after a pulled cable. This also switches off an output that somebody has switched on at the front panel meanwhile.
- **Settings are read back.** `set_output()` and `set_input()` raise an error if the state does not match, and so does a supply's voltage or current that reads back well above the request.
- **Live outputs change in a safe order:** a supply lowers one setting before it raises the other, and a load changes mode with its input off.
- **Closing MetriDeck with an output on asks first:** switch off and close, leave on and close, or cancel. The question also lists outputs that other programs switched on. If switching off cannot be confirmed, the window stays open and names the output.

### New

- **Safe State switches everything off, ahead of anything queued and whoever is in control,** and reports each output as confirmed off, sent but not confirmed, or possibly still on. Afterwards no program can switch on or change anything, also after a restart of the service, until somebody re-enables it: `metrideck psu rearm`, `metrideck load rearm`, `rearm()`, or **Enable outputs again** in the panel.
- **New commands:** `metrideck load status|set|on|off|safe|rearm` and `metrideck psu on|safe|rearm|confirm-off`.
- **Siglent SPD3303X CH3** can be switched, and Safe State switches it off. The supply does not report its state, so MetriDeck shows it as UNKNOWN. Once you have looked, record that it is off with **Confirm OFF**, `metrideck psu confirm-off --ch CH3` or `acknowledge_off("CH3")`. After a Safe State this is needed before anything can be switched on or changed.
- **`metrideck status`** shows who controls each supply and load, what is on or may be on, a Safe State in force, and what waits for `confirm-off`.
- **`apply_output()` and `apply_input()`** set values and switch on or off in one request.
- **Imports:** Teledyne LeCroy `.trc` files, Rigol `RG03` files, and the MSO5000's own variant of `RG01`.
- **A bench test for a real supply or load:** `tools/bench_outputs.py` in the source checkout goes through it step by step with a person at the instrument. See [CONTRIBUTING](https://github.com/AlligatorDan/MetriDeck/blob/v0.4.0/CONTRIBUTING.md#a-real-supply-or-load).

### Fixed

**Supplies and loads**

- **Apply could send values nobody chose:** clicking **Apply** before the panel had read the instrument sent the boxes' starting values. Apply now sends only the boxes you have changed, and each load mode keeps its own level. Affects v0.3.0 and v0.3.1.
- **Safe State could be lost when you closed the panel:** a click on **All Outputs OFF (Safe State)** or **Input OFF (Safe State)** while another command was running was dropped if the panel or MetriDeck was closed then, and the outputs stayed on. MetriDeck now switches them off first and then closes. Affects v0.3.0 and v0.3.1.
- **Unknown was shown as OFF:** the panel now starts as UNKNOWN, shows a live output as ON even when its measurement fails, and goes back to UNKNOWN when the connection is lost.
- `metrideck psu set --voltage 40 --off` switches off even though the voltage is refused.
- A panel whose connection was lost connects again on the next click.

**Captures, logs and analysis**

- **Analyse:** now and then a capture dropped out of the tab for a moment while its analysis was being saved, and the result was not shown. It was in the library all the same.
- A capture that cannot be written no longer destroys the file it was to replace (`metrideck fluke capture --npz`), and two captures saved at the same moment in different formats no longer share a name.
- **A log goes on when its `.json` file cannot be written for a moment,** for example while a sync program has it open. The rows were never affected, but the log used to stop.
- **Closing MetriDeck** waits for a LAN scope frame you asked to save, asks first if a recording is being downloaded from a meter, and no longer ends while the scope connection is still busy.

**Imports**

- **Siglent and Rigol waveforms:** Siglent's 16-bit samples were read in the wrong byte order, and the trigger could be on the wrong side in Siglent captures with a delay and in Rigol files. Siglent's two programming guides disagree on the sign of the delay; MetriDeck follows the newer one.
- **CSV** imports use the units in the headings (`mV`, `A`, `ms`).

**Connections**

- **LAN scopes:** if a program is killed in the middle of a capture that went through the service, the service starts the scope again instead of leaving it stopped. A script that opened the scope directly moves to the service once one is running. A setting that cannot be read no longer costs you the capture. A record captured while the scope was waiting for a trigger is no longer called a new one.
- **LAN instruments:** a command that had not arrived when its connection failed is thrown away. The system used to go on trying for some 20 s, so it could still arrive long after MetriDeck had given it up.
- **Serial instruments:** a reply that arrives after its timeout is no longer taken for the answer to a later command. An instrument that does not answer `*IDN?` is connected again after a timeout.
- **Signal generator after an error or Ctrl+C:** `preserved()` switches the generator off first if it was off before, even if another setting cannot be restored, and switches it on again only if its own settings were. Ctrl+C in the middle of a request no longer breaks the connection that this needs.

### Known limitations

- **An instrument that keeps reporting OFF while its output is on is believed,** and if the PC, the cable or the network fails, nothing can be sent. See [what software cannot promise](https://github.com/AlligatorDan/MetriDeck/blob/v0.4.0/docs/guides/cli-and-python-api.md#what-software-cannot-promise).
- **Python driver plugins for supplies and loads are not under the output engine;** only YAML profiles are.
- **Another unit of the same model at a known address is refused** until the service is restarted.
- **CSV imports:** a time heading of only `t (ms)` is not recognised, and its units are then ignored. A single missing or repeated row can go unnoticed when the times are printed with few digits.
- **Signal generator:** if the reply interrupted by Ctrl+C never arrives in time, the generator can still stay on.

All known gaps are listed in [known issues](https://github.com/AlligatorDan/MetriDeck/blob/v0.4.0/docs/known-issues.md).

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
