# CLI, Python API & `pytest` Reference

Every CLI command works headlessly with **zero `PySide6` imports**. Pass `--json` before the subcommand for machine-readable output (e.g. `metrideck --json info`), and `--fake` to run against the built-in simulator.

**Exit codes:** `0` ok/pass · `1` check failed (including no signal or clipped signal) · `2` error (instrument not found, comms/timeout, bad arguments, format/parse error, scope stopped) · `130` interrupted with Ctrl-C (except `watch`, which exits `0`).

---

## Command-line reference

### Bench oscilloscopes (Hantek default, or `-i <scope>`)

`-i <scope>` is a Siglent HD, a Rigol DHO or a Hantek 2C/2D handheld from your instrument list. Of the commands below, these take `measure` and `capture`.

| Command | What it does |
| --- | --- |
| `metrideck info` | Identity + all settings |
| `metrideck get ch1` (`ch2`, `timebase`, `trigger`, `gen`, `acquire`) | Show one settings group |
| `metrideck set ch1 scale=2 offset=0 coupling=dc` | Change settings (accepts `500u`, `1k`, `2M`) |
| `metrideck set ch1 bwlimit=on invert=off` | Bandwidth limit and invert |
| `metrideck set timebase scale=500u` | Timebase scale |
| `metrideck set trigger source=ch1 level=2.5 slope=rise sweep=auto` | Edge trigger (`holdoff=10u` also supported) |
| `metrideck trigger pulse when=greater width=400u level=2.5` | Trigger modes: `edge pulse slope timeout interval runt video pattern uart lin can i2c spi`; bus data as `data=0x12,0x34` |
| `metrideck trigger force` | Force one acquisition |
| `metrideck acquire type=average count=16` | Acquisition type (`normal`/`average`/`peak`) and averages |
| `metrideck gen sine 1k 2 [--offset 0] [--duty 25] [--on/--off]` | Signal generator (`metrideck gen off` turns it off) |
| `metrideck arb 1 wave.csv` | Upload one period (`-1..1`, `.csv`/`.txt`/`.npy`) into ARB slot 1–4, then `metrideck gen arb1 1k 2` |
| `metrideck mod am freq=200 depth=100` / `fm ...` / `off` | Generator modulation |
| `metrideck burst 3` / `infinite` / `fire` / `off` | Generator burst |
| `metrideck measure ch1 freq vpp duty [--computed] [--enable]` | Scope or computed measurements (works with `-i <scope>`, without `--computed`) |
| `metrideck capture --out rec --format auto\|npz\|parquet\|hdf5` | Capture enabled channels into pluggable storage (`--npz`, `--csv`, `--plot` also supported; `--points 4k\|40k\|400k\|4M\|8M` for deep reads) |
| `metrideck find ch1 pulses width_lt=400u [--points 400k] [--captures 10]` | Event search (exit `0` none, `1` found): `pulses`, `gaps`, `runts`, `outside`, `period_outliers` |
| `metrideck spectrum ch1 [--window flattop] [--unit dBV] [--peaks 5] [--csv spec.csv]` | Amplitude spectrum, strongest peaks, and THD |
| `metrideck stats ch1 [periods\|widths\|duty\|histogram]` | Cycle statistics (period jitter) or sample histogram |
| `... --from rec.npz` (or `.parquet` / `.h5`) | Run `find`, `spectrum`, or `stats` on a saved capture without opening a scope |
| `metrideck check ch1 freq 990..1010 [--computed] [--enable]` | Pass/fail check |
| `metrideck mask board7.npz --reference golden.npz --ch 1 --tol-v 100m [--tol-t 2u]` | Does a saved capture look like the one of a good board? ([below](#masks-a-waveform-against-a-good-one)) |
| `metrideck watch ch1 freq vpp --every 0.5` | Live readout (Ctrl-C to stop) |
| `metrideck raw ":TIMebase:SCALe?"` | Send any raw SCPI command (see [Troubleshooting & firmware quirks](troubleshooting-and-service.md#5-known-limitations--hantek-firmware-quirks)) |

`--enable` turns a channel on for that one command and restores it afterwards. `set` and `gen` leave their changes in place; `measure`, `capture`, and `check` do not alter scope settings. `capture` of a LAN scope (`-i <scope>`) warns if there is no new record, and `--json` has `fresh` and `triggered`.

### Multi-vendor SCPI drivers, bench DMMs, power supplies & importers

| Command | What it does |
| --- | --- |
| `metrideck drivers list` | List built-in, YAML-profile, LAN-scope, and entry-point drivers with hardware-tested vs. protocol-compatible status |
| `metrideck instruments add <model> <address-or-port> [--id NAME]` | Register a LAN scope (`192.168.1.50:5025`), a Hantek 2C/2D handheld (`COM7`), SCPI meter/PSU, Fluke ScopeMeter (`COM6`), or OpenLCR |
| `metrideck instruments list` / `remove ID` / `scan [--add]` | Manage registered bench instruments |
| `metrideck instruments forget PORT_OR_ADDRESS [--model MODEL]` | Say that you have looked, and that a supply, load or I/O board that was left on there is off. Only for one that is no longer in the instrument list. `--model` says which one, if several have had that port. It switches nothing |
| `metrideck status` | Show who holds or controls each registered instrument, and any supply or load output that is on, may be on, waits for `confirm-off`, or has an OFF that is not confirmed (starts no service). While no service runs, it names the outputs of I/O boards that the last one could not make safe |
| `metrideck meter read <target> [--function VDC] [--field primary] [--fake]` | Take one reading from a configured SCPI DMM or profile |
| `metrideck meter watch <target> [--interval 1.0] [--count N] [--fake]` | Stream live SCPI meter readings |
| `metrideck psu status <target> [--channel CH1] [--fake]` | Read channel voltages, currents, setpoints, and output states (`UNKNOWN` if the supply did not say). While an OFF or Safe State of an output is not confirmed, its line says so, and `needs_off` is `true` in `--json` (`load status` does the same) |
| `metrideck psu set <target> --channel CH1 --voltage 5.0 --current 0.5 [--on/--off] [--fake]` | Set voltage/current limits (enforcing profile bounds & readback verification). `--off` is sent first, `--on` last |
| `metrideck psu on <target> [--channel CH1]` / `psu off <target> [--channel CHANNEL]` | Switch one output on (default `CH1`), or off (default: every output, one ordinary OFF each) |
| `metrideck psu safe <target>` | Safe State: every output off now, ahead of anything queued, and a result for each (exit `2` if one may still be on). Nothing is switched on or changed again until `psu rearm` |
| `metrideck psu rearm <target>` | Allow changes again after a Safe State |
| `metrideck psu confirm-off <target> --ch CH3` | Say, having looked at the supply, that an output which cannot report itself is off |
| `metrideck load status\|on\|off\|safe\|rearm <target> [--fake]` | Read or switch an electronic load's input; `safe` and `rearm` as for `psu` |
| `metrideck load set <target> [--mode CC\|CV\|CR\|CP] [--level 1.5] [--on/--off] [--fake]` | Set mode and level; a live load changes mode with its input off |
| `metrideck safe` | One Safe State for every supply, load and I/O board: supplies, loads and fans at once, relays after them ([details](bench-io.md#one-safe-state-for-the-whole-bench)). In Python: `metrideck.bench_safe_state()` |
| `metrideck io status\|set\|read\|run\|safe\|rearm\|errors <target> ...` | Relays, fans and sensors on a microcontroller or a Raspberry Pi, by a description file (see [I/O boards](bench-io.md)) |
| `metrideck io try <file> <port>` / `io check <target> [output=value ...]` | Try a description file while writing it; test a finished board, its timer included |
| `metrideck import <file> [--name ...] [--format auto\|csv\|rigol-wfm\|tek-wfm\|siglent-bin\|lecroy-trc] [--storage auto\|npz\|parquet\|hdf5]` | Import external oscilloscope captures into the Library (exit `0` ok, `2` format/parse error) |
| `metrideck report <record> ... [--group] [--name ...] [--out DIR]` | Excel report of saved captures, LCR sweeps and batches, and logs ([below](#reports-of-saved-records)). `metrideck report --list` shows what there is. With the name or folder of a test run: [its report](test-plans.md#the-report-of-a-run), as HTML and Excel |
| `metrideck run <plan.yaml> --check [--bind ROLE=INSTRUMENT] [--bench FILE]` | Look for mistakes in a test plan, each with its line. Nothing is opened or switched |
| `metrideck run <plan.yaml> --fake [--sim FILE] [--uut NAME] [--operator NAME] [--out DIR] [--junit FILE] [--report always\|failed\|never] [--excel]` | Carry out a test plan on simulators; on real instruments it is not possible yet. Exit `0` passed or nothing checked, `1` a limit was not met, `2` something did not work or a guard tripped, `130` stopped by a person. Ctrl-C stops it and switches everything off; a second one is an Emergency Abort. `--sim`: what the simulated instruments read, and which faults happen when ([guide](test-plans.md#a-simulated-board)) |
| `metrideck log --read hantek:ch1.freq --read fixture:t_board --every 8 --duration 30m` | Synchronized logging of scopes, meters, supplies, loads and I/O boards (see [Logging, Storage & Importers](logging-storage-and-importers.md)) |

For Fluke ScopeMeter (`metrideck fluke ...`) and OpenLCR (`metrideck lcr ...`) commands, see the [Fluke & OpenLCR Guide](fluke-and-openlcr.md).

### Reports of saved records

`metrideck report` writes the same Excel report as the **Report** tab, without the desktop app:

```powershell
metrideck report --list                               # what there is, newest first
metrideck report "3V3 Rail"                           # by its name in the Library
metrideck report "3V3 Rail" --group                   # and everything from the same Capture all or log
metrideck report sweep.lcr-sweep.json bench.csv --name "Board 7" --out reports
```

- A record is a file, or the name of a capture, sweep, batch or log. Upper and lower case are the same. If two records have
  that name, the command lists their files and stops: name the file instead.
- The log that a capture was taken in is added by itself, as in the Report tab.
- The sections are the ones ticked in the Report tab. `--with SECTION` and `--without SECTION` change them for this report.
- `metrideck --json report ...` prints the folder, the workbook and what is in it.
- Exit code 2: a record was not found or cannot be read, or the report could not be written. No half-written folder is left behind.

From Python: `metrideck.records.library.Library`, `metrideck.records.find` and `metrideck.records.report.export_report`.

### Masks: a waveform against a good one

Save a capture of a board that is known to be good: that is the reference. Another capture passes if it stays within so many volts
and so much time around it. That finds what numbers such as `vpp` and `freq` miss: ringing, a dent in a ramp, a missing pulse.

```powershell
metrideck capture --out golden                        # of the good board
metrideck capture --out board7                        # of the next one, with the same settings
metrideck mask board7.npz --reference golden.npz --ch 1 --tol-v 100m --tol-t 2u --svg board7.svg
```

```text
FAIL  CH1: outside by up to 385.7 mV (at 300 us from the trigger): 300 us, 515 us to 524 us, 533 us to 549 us
```

- Both are laid over each other at the trigger, and never shifted to fit. Use the same trigger settings for both, with
  `sweep=normal`: on `auto`, a signal that does not reach the level is captured at any moment.
- One sample outside is a fail. If a good board fails because of its noise, take a larger `--tol-v`: at least a few of the scope's
  steps, which are V/div ÷ 25 on the Hantek bench scopes (80 mV at 2 V/div).
- `--tol-t` is at least one sample, and that is also its default: a trigger is known no better.
- A pass shows its **margin**: how far the waveform stays from the edge of the mask, at its closest. Below 0 it is outside.
- `--from -10u --to 50u` judges only that part, in seconds from the trigger.
- `--svg FILE` draws the mask, the waveform and what is outside. `--reference-ch` takes another channel of the reference.
- The captures are files, or names of captures in the Library.
- Exit code 0: pass, 1: fail (also a clipped signal), 2: the two cannot be compared. That is so if the capture does not cover the
  whole reference, has fewer samples per second or another unit, or if the reference is clipped or has gaps.

From Python and `pytest`:

```python
scope.check_mask(1, "golden.npz", tol_v=0.1, tol_t=2e-6)     # a fresh capture; raises CheckFailed, as scope.check does
scope.last_mask.svg()                                        # the picture of it

result = cap.ch1.mask("golden.npz", tol_v=0.1)               # any capture, also of a LAN scope or a Fluke
result.passed, result.margin, result.outside                 # .outside: each part with .start, .stop, .by and .at
```

With the `scope` fixture, a test that fails on a mask saves the picture beside its capture. Masks in test plans come later.

### Test plans

A test plan is a board test as a YAML file. `metrideck run` checks it, carries it out (on simulators so far), and switches everything off however it ends. In Python and `pytest` the same is `metrideck.runner.run_plan`. Everything about it is in the guide [Test plans](test-plans.md).

### Outputs and safe state

Every supply and load goes through its **output engine** in the MetriDeck service, which is started if it is not running. The engine is the only thing that talks to the instrument, so every program sees the same state and the same rules. A supply or load has to be registered (`metrideck instruments add`); it is never opened directly or by address alone. `fake=True` gives a simulated instrument with an engine of its own.

MetriDeck treats an output as OFF only once the instrument has reported it, twice in a row. One reply can be wrong and look right, so everything an ON or an OFF depends on (a state, a setting, a load's mode, which instrument it is) is asked until two replies in a row agree. That costs one more query for each ON and for each setting it is decided on, and two for each setting that is written. If an output is seen to be ON again within 3 s, its OFF did not work: it is sent again, up to three times in 30 s, and nothing may be changed, by any program, until it holds. Each output is ON, OFF or UNKNOWN. An output the instrument cannot report, such as CH3 of an SPD3303X, stays UNKNOWN, with what was last sent to it.

| What happens to a program | Outputs it switched on |
| --- | --- |
| It closes properly: `close()`, the normal end of a `with` block, or a finished CLI command | Stay as they are, if the program was told they are on (see below) |
| A `with` block ends with an exception or Ctrl+C, or a CLI command fails | Switched off |
| It ends without `close()`, is killed, or its connection to the service is lost | Switched off by the service |
| It is stopped from the MetriDeck window (**Stop the script**), or another program calls `override()` | Switched off |
| The service stops while the program still uses it | Switched off |

"Switched off" means that OFF is sent, checked where the instrument can report it, and tried once more on a new connection. If that fails too, the output may still be on: the log says so, `metrideck status` shows it, and nobody else may change the instrument until the output is confirmed off. If the OFF did not even reach the instrument (a cable, a network, its mains), it goes out by itself as soon as the instrument can be reached again.

**An output is left on only for a program that knows it is on.** The program's side confirms to the service every answer that says an output was switched on; nothing has to be done for that in a script. An ON the program never heard of (its call timed out or was cut short, or the answer was lost on the way) is switched off when the program ends, however it ends. Asking for the ON again is enough: the output is then found on, and the program is told.

**What a program asks for last counts.** An OFF that did not work is still to be done: a new load mode does not switch that output on again. Asking for ON again does, and takes the program's own OFF back.

To keep outputs on in all of these cases, for a long soak test for example, opt out with `keep_outputs_on`. Stopping the script from the window, `override()` and Safe State still switch them off, and so does the end of a program for an ON it was never told of, or one of which an earlier attempt may still arrive. The instrument is registered once first, then opened by its id:

```bash
metrideck instruments add siglent-spd3303x --address tcp://192.168.1.50:5025
```

```python
from metrideck import open_instrument

with open_instrument("siglent-spd3303x", options={"keep_outputs_on": True}) as psu:
    psu.apply_output("CH1", volts=3.3, amps=0.5, on=True)    # safe order, also while it is live
    print(psu.read_output("CH1"), psu.output_state("CH1"))   # .on is True, False or None (unknown)
    psu.safe_state()                                         # one result per output; SafeStateError if one may be on
    psu.rearm()                                              # needed before anything is switched on again
    psu.acknowledge_off("CH3")                               # after looking: CH3 cannot report itself
```

**One program at a time controls a supply or load.** The first one to change something takes control. Others can read the instrument and switch its outputs off, but a change raises `metrideck.ControlDenied`. A program lets go when it closes, or with `release_control()` while nothing it switched on is on.

**In the desktop nobody has to be overridden.** If a script controls what you want to change, a popup asks whether to wait for it or to stop it. Stopping it switches off everything it has on, on all of its supplies, loads and I/O boards. From then on it can look, switch off and use Safe State. Everything else is refused (`ControlEnded`: "... was stopped from the MetriDeck window at ...") until somebody clicks **Allow again** there or its process ends; `regain_control()` does not help. Its scopes and meters go on working.

**A decision is made on what was known when it was made.** Each change carries the moment it was decided. If something that matters happened since, it is refused instead of being carried out:

- `metrideck.ControlEnded`: somebody else switched an output off (an ordinary OFF or a Safe State), or took over. A running script cannot switch anything on again by accident. `regain_control()` lets the next change go ahead; call it only when a person has asked for it anew, never in a retry loop.
- `metrideck.SafeStateLatched`: a Safe State was done, by any program. Nothing is switched on or changed, by anyone, until somebody calls `rearm()` (or `metrideck psu rearm`, or **Enable outputs again** in the panel).
- `metrideck.StaleDecision`: the instrument changed since this was decided (the panel's clicks get this). Look again and decide again.

All three are subclasses of `metrideck.NotInControl`.

- `safe_state()` goes ahead of anything queued, on a connection of its own, and returns `confirmed`, `unconfirmed` (the instrument cannot report that output) or raises `metrideck.SafeStateError` with the results. `emergency_off()` is the same.
- **An output that cannot report itself** stays UNKNOWN after OFF, and after it is confirmed too: only a person can see it. Once a person has looked at it, `acknowledge_off("CH3")` (or `metrideck psu confirm-off --ch CH3`, or **Confirm OFF** in the panel) records that it is off. Until then nobody else may take control. This holds after every Safe State as well: nothing is switched on or changed until CH3 has been confirmed off, also after `rearm()` (`metrideck psu rearm` and `psu safe` name what is to be confirmed).
- **An OFF that somebody else asked for blocks everybody until it is confirmed**: one from a Safe State, a stopped script, an Override, the clean-up of a program that ended, or recovery after a restart. That includes the program that had switched the output on. A program's own OFF blocks only the others.
- **A confirmation is about the OFF that was looked at.** `acknowledge_off()` sends the `off_generation` of the output in the last view, and the engine it was seen on. A `generation=` you give needs its `incarnation=` too (`EngineStatus.incarnation` of the view you looked at); without it the confirmation is refused (`ValueError`), as the same number on a restarted service is another OFF. If another OFF was asked for since, for example by a Safe State, or the service was restarted, it is refused with `StaleDecision`: look again, then confirm. A change's result comes with the view it was taken in, in order with every other view, so after your own OFF the default is that OFF, and a late or repeated answer never brings back an older state.
- **An Override hands over control only once everything the other program had on is confirmed off.** It is there for Python only: the desktop stops the script instead. `override()` returns an `OverrideResult`: `granted` is False if an output could not be confirmed off, and `open` names those outputs. Until they are confirmed off (or acknowledged, for one that cannot report itself) nobody can change the instrument.
- **A Safe State outlives the service.** It is recorded with what may still be on, in one write, so after a restart the latch is still in force, a Safe State that was under way is done again, and `rearm()` is still needed. A result (a Safe State, an Override, a clean close) is given only once it is on record. If the record cannot be written, the Safe State still switches everything off and says so in `StopResult.record_error`, and nothing more is switched on or changed until a write works.
- **Nothing is waited for without end.** Every request to the service, waiting for the connection included, gives up after `deadline_s` (150 s; `OutputClient.connect(..., deadline_s=...)`) with `ScopeTimeout`, and so does `close()`. Closing again returns, or raises, what the first `close()` did. An answer that says an output was switched on may take up to a second longer than `deadline_s`, in which it is confirmed to the service. If that confirmation is lost, a warning is logged, the connection is closed and the output is switched off; if only the service's reply to it is lost, the connection is closed too, but with `keep_outputs_on` the output stays on. The service is told how long the request is still waited for, and does not make the change after that (an OFF still goes out). A Safe State goes out on a connection of its own even after the main one was lost. An OFF whose caller gave up waiting still goes out (`UncertainExecution`), but nothing asked for with it (its settings) is done; a change whose caller gave up stops at its next step (what it had already switched on goes off when the program ends, also with `keep_outputs_on`, unless the call returned), and an Override or a rearm whose caller gave up is not done afterwards. An OFF or a Safe State cannot be cancelled through its future. Something asked for where it would have to wait for itself (in a listener that the engine calls, or a `close()` inside that very `close()`) raises `WaitsForItself`: an OFF, a Safe State or an end is then done once the listener returns, an OFF without the settings asked for with it. Anything else is not done.
- **A decision that waited is checked as of when it was made**: for a script, when the call was made (the time it took to reach the service counts too); for the panel, the click. A request that waited before it reached the service, behind another request of the same program or for its connection, is refused with `StaleDecision` if anything changed meanwhile. An Override is also refused if anything changed after it was asked for (`OverrideResult.why`). Rearm and Override are tied to the engine they were decided on, and Safe State revisions are never used twice for an instrument, also across restarts. A setting whose write failed after it went out may still take effect: for a few seconds changes and ON are refused with `UncertainExecution`, then with `StaleDecision` until the program looks again.
- **Supplies and loads have no `preserved()`.** That is on purpose for now, not an omission: it would be the one place where something is switched on while nobody asks for it (see [the design](../design/output-safety.md#deliberately-out-of-scope-preserved)). To try another setting and go back, read it first (`read_output("CH1").voltage_set_v`), change it, and set it back in a `finally`; the output stays on meanwhile. A scope has `preserved()`.
- **An ON that is not seen to land** (its connection failed before the answer, or the output still reads OFF after it) may still take effect. It is never sent again, the output shows as possibly on, and only an OFF sent once it can no longer land (`late_command_window_ms` in the profile, default 3000, counted from when ON went out) ends that; reading OFF does not.
- **An output that read OFF after an ON went out**, or may have gone out (its connection failed first), has a report that cannot be trusted to show OFF: it was never seen to follow that ON. After the next OFF or Safe State it needs a person's word, as CH3 does: `acknowledge_off("CH1")`, `metrideck psu confirm-off --ch CH1`, or **Confirm OFF** in the panel. After a restart of the service, an ON that was on its way blocks the supply until then. A load's mode is not changed while an ON of its input is in doubt: switch it off and confirm first.
- **A setting that may still take effect** (its write failed after it went out, or it read back unchanged) is on record before it is written, so it is still in doubt after a restart: changes and ON are refused for the window, then the settings must be looked at again. A setting that already has the value asked for is not written again, nor is a load mode it already has. A setting the profile cannot read back is always in doubt for the window.
- **An ON can say what it was decided on:** `apply_output("CH1", on=True, expect_volts=5, expect_amps=1)` (for a load `apply_input(on=True, expected_mode="CC", expect_level=0.5)`) reads those settings right before switching on, and switches nothing on, with `StaleDecision`, if one differs at all from what the instrument reports. Pass what the instrument reports (`output_state()`, or `result.output.v_set` after a change), not the value you asked for: an instrument may round a setting (6.004 V asked, 6.00 V set), and 6.004 is then not what it has. The panel always sends what it shows, and does not offer ON for an output whose settings cannot be read back (`OutputView.on_checkable`).
- Raw SCPI to a supply or load is limited to the profile's own queries, one at a time, on one line; what is sent is the profile's own text of it. Writes are refused, so nothing can switch an output without the engine knowing.
- **An OFF goes out whatever else the request says.** A value that is not a number, or a decision the service cannot check, is refused only after the OFF (the error says "it was switched off; nothing else was changed").
- A request id (`request_id` of `safe_state()`, `op_id`) is kept whole, up to 64 printable characters. Use a new one for each request: the same request with the same id again is a resend, which gets the first result and is not done a second time. The last 64 results of a program are kept, and its last 100,000 ids: an older request that arrives again is refused, however late it comes, and so is another request with an id that was used. An OFF or a Safe State goes out in both cases, an OFF without its settings. A longer id is refused, except by an OFF or a Safe State, which go ahead without it. A Safe State answer about another request confirms nothing.
- `metrideck --json psu safe` and `load safe` list what only a person can confirm off in `to_confirm`, and a record that could not be written in `record_error`, also when an output may still be on.
- A service from before this version is refused, and so is a program from before this version by this service (`protected_outputs/6`). Restart the service after updating (`metrideck service --stop`).

#### What software cannot promise

- **If the PC, the cable or the network fails, nothing can be sent.** The service switches off what it can when a program fails, but not when the service itself or its PC fails. When the instrument can be reached again, an OFF that had not reached it goes out by itself: at the next contact, or when the service tries (after 1, 2, 5 and 10 s, then every 30 s; it does not stop for being idle until then). **That also switches off an output somebody has switched on at the front panel meanwhile.** An OFF that did reach the instrument and did not work is not repeated without end: the output stays shown as on and still to be switched off. A command that had not arrived when its connection failed does not arrive later either.
- **An instrument that keeps reporting OFF while its output is on is believed.** One wrong reply, whatever it says, is caught by the second read. Two in a row that say the same are not. Lost, ignored and late commands, and lost and garbled replies, are covered too.
- **An output that comes back on after its OFF is only seen if somebody looks.** MetriDeck switches it off again by itself if it reads the state within 3 s of the confirmed OFF, as the panel does while it polls. A script that asks for nothing does not look, and `query()` does not count as looking. A service that was restarted in between does not know of that OFF.
- **The front panel is not covered.** An output switched on at the instrument is seen as ON at the next look, but nobody answers for it. Within 3 s of a confirmed OFF it is taken for an OFF that did not hold, and switched off again.
- **An output that cannot report itself** (CH3 of an SPD3303X) is only ever as off as the last command sent to it. A person has to look.
- **The engine binds an instrument to the first unit it sees at that address.** If another unit of the same model is put there, it is refused until the service is restarted.
- **The record of what may still be on** (`outputs-obligations.json` in the service directory) survives a restart of the service: the instrument is switched off once it is recognised, and stays blocked until then. If that record is damaged, nobody knows what was on, so every supply and load in the instrument list is locked as after a Safe State, until somebody enables it again with `rearm`. Nothing is switched off for it: check the instruments yourself first. The damaged file is kept as `outputs-obligations.corrupt`.
- **Python driver plugins for supplies and loads are not under the engine.** Only YAML profiles are. A plugin does its own switching, and the service does not switch off what a crashed plugin left on.

> [!WARNING]
> **Software cannot guarantee an output is off.** Use a hardware cut-off for anything that could cause harm.

---

## Python API reference

### Hantek oscilloscope (`Scope`)

```python
from metrideck import Scope, CheckFailed

with Scope.open() as scope:                      # Scope.open(fake=True) = simulator
    print(scope.identity)

    with scope.preserved():                      # restores everything changed in this block
        scope.ch1.set(enabled=True, scale=2, offset=0, coupling="DC")
        scope.timebase.scale = 500e-6
        scope.trigger.edge(source=1, level=2.5, slope="rise")

        scope.ch2.set(enabled=True, scale=0.5, offset=0)
        scope.gen.set("sine", freq=3e3, amplitude=2.0)
        scope.gen.enabled = True

        print(scope.measure(1, "freq", "vpp", "duty"))            # scope's own measurements
        print(scope.measure(2, "freq", "vrms", computed=True))    # computed from a capture

        cap = scope.capture()                    # fresh acquisition, both channels, same moment
        cap.ch1.time, cap.ch1.volts              # numpy arrays
        cap.ch2.freq(), cap.ch2.vpp(), cap.ch2.duty()
        cap.to_csv("run.csv"); cap.save("run.npz"); cap.plot("run.png")

        scope.check(1, "freq", 990, 1010)        # raises CheckFailed if out of limits or no signal

        # Arbitrary waveform: one period, values -1..1 (resampled to 4096 pts for ARB slot 1-4)
        scope.gen.upload_arb(1, [1.0] * 25 + [-1.0] * 75)
        scope.gen.set("arb1", freq=1e3, amplitude=2.0)
```

`preserved()` restores the generator shape, while uploaded ARB tables remain in their slot.

### Triggers, acquisition, modulation & burst

```python
with Scope.open() as scope, scope.preserved():
    t = scope.trigger
    t.pulse(source=1, when="greater", width=400e-6, level=2.5)
    t.interval(source=1, edge="rising", when="greater", time=1.1e-3)
    t.timeout(source=1, polarity="positive", time=2e-3)
    t.slope_time(source=1, when="greater", time=20e-6, high=4, low=1)
    t.runt(source=1, polarity="positive", when="greater", time=1e-6, high=3, low=1)
    t.uart(source=2, condition="data", baud=9600, data=0x31, level=1.6)
    t.i2c(scl=1, sda=2, condition="data", address=0x50, data=[0x12])
    t.spi(clk=1, data_source=2, width=8, data=0xA5, mask=0xFF)
    t.can(source=1, condition="data_id", baud=500_000, id=0x123, data=[0xAB])
    t.lin(source=1, condition="id", baud=19200, id=33)
    t.video(source=1, standard="pal", sync="line", line=100)
    t.pattern(ch1="high", ch2="low")
    t.edge(source=1, level=2.5)
    t.holdoff = 1e-6
    t.sweep = "normal"                           # capture() raises NoTrigger if nothing matches
    cap = scope.capture(timeout_s=2)

    scope.acquire.set(type="average", count=16)  # normal | average | peak
    scope.ch1.set(bwlimit=True, invert=False)

    scope.gen.set("sine", 2e3, 2.0); scope.gen.enabled = True
    scope.gen.modulate("am", 200, depth=80)      # or ("fm", 100, deviation=500); wave="square"
    scope.gen.modulate_off()
    scope.gen.burst(3); scope.gen.fire_burst()   # burst(None) = infinite; burst_off()
```

All arguments are validated before sending; omitted arguments keep current scope values, and `preserved()` restores everything. A generator that is on goes off while its settings are put back. If the program dies, the service switches off the generator that it had used.

### LAN oscilloscopes, pluggable storage & external importers

```python
import metrideck
from metrideck.instruments.scpi_scopes import SiglentHD, RigolDHO

# Zero-driver LAN scopes (fake=True uses TCP loopback simulator)
with SiglentHD.open("192.168.1.50:5025") as scope:
    cap = scope.capture(channels=[1, 2])

# Pluggable storage (NPZ / Parquet / HDF5) with slice-on-read
path, fmt, notice = metrideck.save_capture_data(cap, "deep_run", fmt="auto")
window = metrideck.load_capture_data(path, start=100_000, stop=110_000)

# External capture import (CSV, Rigol RG01 .bin, Tektronix :WFM#003, Siglent WAVEDESC)
imported = metrideck.import_capture("bench_dump.wfm")
print(imported.format, imported.capture.ch1.vpp(), imported.settings)
```

### Hantek 2C/2D handhelds with hantek2xx2-fw

The Hantek 2C42, 2C72, 2D42 and 2D72 work with MetriDeck if they run the open firmware [hantek2xx2-fw](https://github.com/anarsoul/hantek2xx2-fw), which speaks SCPI over USB. Hantek's own firmware speaks another protocol and is not supported. MetriDeck does not install the firmware: that is up to you, by the instructions of its author. The driver was checked with firmware `v0.1.0` in its author's [simulator](https://github.com/anarsoul/hantek2xx2-fw/blob/main/SIMULATOR.md), which runs the real firmware, but not yet on an instrument.

> **USB is not isolated from the inputs.** The probe ground is connected to the ground of the computer. Do not measure a circuit at another ground potential, with the scope or the multimeter, while the cable is connected.

```bash
metrideck instruments add hantek-2xx2 COM7 --id handheld     # `metrideck instruments scan` finds the port
metrideck -i handheld capture --npz check.npz
metrideck -i handheld measure ch1 freq vpp
metrideck meter read handheld --function VDC                 # switches the instrument to its multimeter
```

```python
from metrideck import Hantek2xx2

with Hantek2xx2.open("COM7") as scope:          # fake=True: a simulator
    scope.set_channel(1, vdiv=0.5, probe=10)
    scope.set_timebase(1e-3)
    cap = scope.capture()                       # both channels of the same capture, 3072 points each
    scope.set_function("RES")                   # the multimeter; the scope is stopped meanwhile
    print(scope.read_measurement().value)
    scope.run()                                 # back to the scope
```

- **Scope or multimeter:** the instrument does one at a time. While the multimeter is selected, a capture is refused. Press **Scope** on the instrument, click **Run** in **Waveforms** or **Back to oscilloscope** in **Meters**, or call `run()`.
- **Multimeter functions:** `VDC`, `VAC`, `MVDC`, `RES`, `CONT`, `DIODE`, `CAP`, `ADC`, `AAC` (A input), `MADC`, `MAAC` (mA input). In the desktop, choose one in **Meters** and click **Switch to multimeter**.
- **Live readings and logs never switch the instrument.** While the oscilloscope is selected, the tile in **Meters** is empty, and so is `handheld:primary` in a log. While the multimeter is selected, readings such as `handheld:ch1.vpp` are empty. The journal of the log says why, and in which unit the multimeter measured.
- **Steps:** V/div and time base only take the steps of the instrument. It would silently round another value, so MetriDeck refuses it.
- **Live** in the desktop shows up to about 20 captures a second, and fewer from 1 ms/div on, where the capture itself takes longer. In Python, `live_frame()` gives the next capture and its settings in the same way.
- **Remote mode:** tick it next to **Live** for up to about 60 captures a second. The instrument shows `Remote control is active.` instead of its traces until Live stops. In Python: `set_remote_mode(True)`. It also ends when the program does.
- **Slow time bases:** a capture is 30.7 divisions long. MetriDeck waits for a whole one, up to 20 s, which is enough up to 500 ms/div. For slower ones, press **Run/Stop** once the capture is there, and capture then.
- **No trigger:** you get the capture from before with `fresh=False`, as with the LAN scopes. A log writes no value then.
- **Generator of the 2D models:** MetriDeck does not control it. It would have to go off by itself when a program dies, as the one of the DSO2D15 does.

### Deep capture & analysis

`capture(points=N)` reads a deeper record from Hantek memory and always restores the prior depth on return, error, or Ctrl-C (except a double Ctrl-C; see [Troubleshooting](troubleshooting-and-service.md)).

| Points per channel | Channels | Sample rate at 500 µs/div | Record | Transfer |
| --- | --- | --- | --- | --- |
| 4 000 (default) | 1 or 2 | 0.5 MSa/s | 8 ms | < 0.5 s |
| 40 000 | 1 / 2 | 5 MSa/s | 8 ms | 1.3 s / 2.7 s |
| 400 000 | 1 / 2 | 50 MSa/s | 8 ms | 15 s / 30 s |
| 4 000 000 | 1 / 2 | 250 / 125 MSa/s (cap) | 16 / 32 ms | 2.5 min / 5 min |
| 8 000 000 | 1 only | 250 MSa/s (cap) | 32 ms | 5 min |

Sample rate = `points / (16 × timebase)`, capped at 250 MSa/s (1 ch) or 125 MSa/s (2 ch); budget ~40 s per million samples per channel over Hantek USB (~26 kB/s).

```python
cap = scope.capture(points=400_000, progress=lambda done, total: print(f"{100 * done // total}%"))
tr = cap.ch1

for ev in tr.find.pulses(width_lt=400e-6, polarity="either"):
    print(ev.time, ev.width)
tr.find.gaps(longer_than=2e-3)
tr.find.runts(low=1.0, high=4.0)
tr.find.outside(lo=-0.5, hi=5.5)
tr.find.period_outliers(tol=0.02)
zoom = tr.window(ev, before=50e-6, after=50e-6)

tr.stats.periods()                               # Stats(count, mean, std, min, max, pk_pk)
tr.stats.widths("positive"), tr.stats.duty(), tr.stats.histogram()
sp = tr.spectrum(window="flattop", unit="dBV")   # rect hann hamming blackman flattop; dBV Vrms V
sp.peaks(5), sp.thd(harmonics=5)

scope.check_no_events(1, "pulses", width_lt=400e-6, points=400_000, captures=5)
```

The same functions work on any NumPy array (`metrideck.analysis.pulses`, `cycles`, `describe`, `histogram`, `spectrum`). An edge needs at least 3 ADC counts; otherwise finders raise `UnusableSignal` (`ValueError`), never "no events".

- **Scope measurement items:** `vmax vmin vpp vtop vbase vamp vavg vmid overshoot preshoot period freq rise fall duty nduty pwidth nwidth`.
- **Computed items (`computed=True`):** `vmax vmin vpp vavg vrms period freq duty rise`. (`vrms` is computed-only on Hantek because firmware returns a placeholder.) Rise and fall time are from 10 % to 90 % between the two levels at which the signal rests, so overshoot and spikes do not count.

### Error hierarchy (all derive from `DsoError`)

| Error | Meaning |
| --- | --- |
| `ScopeNotFound` | No scope found on USB / endpoint |
| `ScopeTimeout` | Instrument did not answer in time |
| `ProtocolError` | Malformed instrument response |
| `NoTrigger` | No waveform arrived (Normal sweep, no signal) |
| `InvalidMeasurement` | Instrument could not measure (no signal) |
| `SettingMismatch` | `strict=True`: instrument kept a different value |
| `CheckFailed` | Measurement out of limits or no signal (`value is None`) |
| `PlanFailed` | A [test plan](test-plans.md) did not pass (`RunRecord.assert_passed()`). A `CheckFailed`, with the record in `run` |
| `ImportFormatError` | Unsupported, truncated, or corrupt external capture file (`ValueError`) |

**Data integrity checks:**
- **Clipped signals:** Signals beyond ADC range fail voltage items (`vmax`, `vpp`, …) with `"signal clipped"` while time items (`freq`, `duty`) still work. On Siglent, Rigol and Hantek 2C/2D scopes a signal counts as clipped when a sample is at an end of the range of the sample format (not yet checked on a real instrument); their `measure()` then gives no value for a voltage.
- **Stale frames:** Capture metadata is checked against current scope settings; stale frames are retried once and rejected.
- **Stopped scope:** Checks on a stopped scope error; `capture()` returns the frozen frame with `capture.fresh == False`. Saved captures preserve `fresh` (`None` on legacy NPZ files).
- **Read-back & retry:** Settings that a scope clamps or drops are read back, retried, and logged (`Scope.open(strict=True)` raises `SettingMismatch`).

---

## I/O boards

```python
from metrideck import open_instrument

with open_instrument("fixture") as io:      # a relay, a fan, a probe on a board of your own
    io.set("dut_power", "on")
    print(io.read("t_board"))               # "24.6 degC" or "fault: open"
```

The board is described by a file, and the same rules hold as for supplies and loads, a little simpler. Everything about it is in the guide [I/O boards: relays, fans and sensors](bench-io.md).

---

## Board tests with `pytest`

Installing `metrideck` registers the `pytest11` plugin providing `scope` and `instrument(id)`:

```python
def test_clock_and_rail(scope, instrument):
    scope.ch1.set(scale=2)
    scope.timebase.scale = 500e-6
    scope.check(1, "freq", 990, 1010)
    scope.check(1, "vpp", 4.5, 5.5)

    meter = instrument("fluke123")
    assert meter.readings(["A.main"])["A.main"] is not None
```

```powershell
python -m pytest path/to/test_board.py -v                   # real hardware
python -m pytest path/to/test_board.py -v --metrideck-fake  # built-in simulator
```

- **Plugin flags:** `--metrideck-fake`, `--metrideck-resource <visa>`, `--metrideck-artifacts DIR`, `--metrideck-direct`, `--metrideck-wait-scope S`.
- On failure, the last (or fresh) capture is saved to `metrideck-artifacts/<test>.npz` (plus `.png` when `[plot]` is installed).
- With `--metrideck-fake`, `instrument(...)` takes the names in your instrument list, or the name of a model such as `fluke123` or `openlcr`. Any other name is an error.
- `scope` restores every setting changed during a test, and the test fails if the scope did not take them back; `instrument("fluke123")` does **not** restore meter settings. See [`examples/test_example_board.py`](../../examples/test_example_board.py).
- A [test plan](test-plans.md#from-python-and-pytest) is a test in one line: `run_plan("buck.yaml", fake=True, sim="good_board.yaml").assert_passed()`.
- **Speed tip (Hantek USB):** Group related checks in one test and compute multiple items from a single `capture()` rather than taking separate live acquisitions per assertion (~1.5 s per acquisition + ~0.9 s per scope measurement).
