# Test Plans

A **test plan** is a YAML file that says which instruments a board test needs, what to do in which order, and which readings are good. MetriDeck checks the whole plan first, carries it out, switches off what it has switched on, and leaves a record of everything that was read.

> [!IMPORTANT]
> Running test plans on **real instruments** is new, and **no real instrument has been run that way yet**: it was tested through a real MetriDeck service with simulated instruments behind it. Stay at the bench for the first runs, and read [On your instruments](#on-your-instruments) before. Until it has been checked on a bench, the format of the plans may still change, too.

- [Try it](#try-it)
- [A plan](#a-plan)
- [Roles: which instrument does what](#roles-which-instrument-does-what)
- [Steps](#steps)
- [Readings, values and limits](#readings-values-and-limits)
- [Sweeps, and what happens when a limit is not met](#sweeps-and-what-happens-when-a-limit-is-not-met)
- [Guards](#guards)
- [On your instruments](#on-your-instruments)
- [How a run ends](#how-a-run-ends)
- [A simulated board](#a-simulated-board)
- [From Python and `pytest`](#from-python-and-pytest)
- [The report of a run](#the-report-of-a-run)
- [The record of a run](#the-record-of-a-run)

---

## Try it

The folder [`examples`](../../examples) has two plans with a simulated board each. They need no hardware:

```powershell
cd examples
metrideck run rc_filter.yaml --check --fake                        # only look for mistakes
metrideck run rc_filter.yaml --fake --sim rc_filter.sim.yaml       # carry it out

$env:METRIDECK_PROFILES_DIR = "boards"                             # this one has an I/O board of its own
metrideck run buck_board.yaml --fake --bind fixture=buck-fixture --sim buck_board.sim.yaml --uut SN-001
```

[`rc_filter.yaml`](../../examples/rc_filter.yaml) measures a low-pass filter with a generator and a scope. [`buck_board.yaml`](../../examples/buck_board.yaml) tests a voltage converter with a supply, a load, a multimeter and a relay board, and watches its temperature. [`test_example_plans.py`](../../examples/test_example_plans.py) carries out both in `pytest`, on good boards and on bad ones.

To run a plan on your own instruments, leave out `--fake` and `--sim`. Before that, `--check` without `--fake` says which instrument gets which role, and which models nobody has tested with MetriDeck yet.

## A plan

```yaml
metrideck_plan: 1                 # the version of the format
name: 3.3 V regulator
roles:
  rail: {is: supply, max_volts: 6, max_amps: 0.5}
  dmm:  {is: meter}
steps:
  - id: power
    set_output: {role: rail, volts: 5, amps: 0.2, on: true}
  - id: starts
    wait_until: {read: dmm.vdc, min: 3.2 V, timeout_s: 2}
  - id: vout
    measure: {read: dmm.vdc, min: 3.25 V, max: 3.35 V}
  - id: idle_current
    measure: {read: rail.CH1.current, max: 5 mA}
teardown:
  - set_output: {role: rail, on: false}
```

- Each step has exactly one action. Its `id` is its name in the record; without one it is called by its number (`#3`).
- Everything that MetriDeck does not know is a mistake: a misspelt key is never ignored. `--check` lists all mistakes at once, each with its line.
- A plan has no conditions, variables or Python, so one from somebody else can be read and checked before it is used. Whoever needs more calls plans [from Python](#from-python-and-pytest).

## Roles: which instrument does what

Steps name a role, never an instrument, so the same plan works on another bench. A role is the instrument with the same id in your instrument list (`metrideck instruments list`), unless you say otherwise:

```powershell
metrideck run plan.yaml --check --bind rail=kiprim --bind dmm=owon
metrideck run plan.yaml --check --bench my_bench.yaml
```

```yaml
metrideck_bench: 1
bind: {rail: kiprim, dmm: owon}
```

With `--fake`, a role without an instrument gets a simulator that suits it, and `--bind` also takes the name of a model (`rail=siglent-spd3303x`). Only an I/O board always has to be named, as its description file says what it is.

| `is:` | Besides | Instruments |
| --- | --- | --- |
| `supply` | `channel: CH1` if it has several; at least one of `max_volts`, `max_amps`, `max_watts` | Power supplies with a YAML profile |
| `load` | At least one of the same three | Electronic loads with a YAML profile |
| `generator` | | The Hantek DSO2D15 |
| `scope` | | Every scope. A Fluke captures, but is set up by hand before the run |
| `meter` | | Bench multimeters and Fluke ScopeMeters |
| `lcr` | | OpenLCR |
| `io` | `uses: [relay, t_board]`: the outputs, inputs and actions that the plan needs | [I/O boards](bench-io.md) |

`max_volts` and the others are the most that the board under test may get. A step that sets more is a mistake in the plan, found before anything is switched on. They are about what the plan sets; they do not measure what flows. Each mode of a load needs the limit of its own level (`CC` `max_amps`, `CV` `max_volts`, `CP` `max_watts`), and `CR` needs `max_volts` and one of the other two.

## Steps

| Action | Example |
| --- | --- |
| `set_output` | `{role: rail, volts: 5, amps: 0.5, on: true}`. Settings and switch can also be set in separate steps |
| `set_load` | `{role: sink, mode: CC, level: 0.5, on: true}`. Modes: `CC`, `CV`, `CR`, `CP` |
| `set_generator` | `{role: gen, shape: sine, freq: 1k, amplitude: 2, offset: 0, on: true}`. `amplitude` is peak to peak |
| `set_io` | `{role: fixture, dut_power: on, fan: 50}`: names and values as in the board's description file |
| `run_io` | `{role: fixture, action: move, steps: 200}` |
| `set_scope` | `{role: scope, ch1: {scale: 2, coupling: DC}, timebase: {scale: 500u}, trigger: {source: ch1, level: 2.5}}`. Put back at the end of the run |
| `wait` | `{seconds: 0.5}` |
| `wait_until` | `{read: dmm.vdc, min: 4.9 V, timeout_s: 5}`. Too late is an `ERROR`; with `on_timeout: fail` it is a `FAIL` |
| `measure` | `{read: dmm.vdc, min: 4.9 V, max: 5.1 V}`. Without a limit the reading is only recorded |
| `capture` | `{role: scope, channels: [1, 2], check: {ch1.vpp: {max: 50 mV}}}`. Every `check` is computed from the one capture, which is saved |
| `lcr_sweep` | `{role: lcr, freqs: [100, 1k, 10k], func: C, sec: ESR}`: the names of `metrideck lcr sweep` |
| `compute` | `{ratio: [p_out, p_in], min: 0.85}`, `difference` or `product` of two earlier results |
| `operator` | `{do: "Connect the probe"}` waits until it is done. `{ask: "Is the LED green?"}` is passed or failed |

The **teardown** has the same kind of steps, but only those that make something safe: switching off, `set_io`, `run_io`, `wait` and `wait_until`. A `wait_until` that is not met there is no pass either.

## Readings, values and limits

A reading is written `ROLE.READING`:

| Of | Readings |
| --- | --- |
| a supply or load | `rail.CH1.voltage`, `rail.CH1.current`, `sink.voltage`, `sink.current` |
| a bench multimeter | `dmm.vdc`, `vac`, `idc`, `res`, `freq` select what they measure. `dmm.primary` is whatever it is showing |
| a scope | `scope.ch1.freq`, `scope.ch1.vpp` and so on, as the scope measures them itself |
| an I/O board | `fixture.t_board`, by the names in its description file |

`--check` suggests the right name if one is misspelt.

- Numbers take suffixes and units: `500u`, `1k`, `50 mV`. A unit has to fit the reading. Without one, a limit is in whatever the reading is in.
- A reading that is a word, like a lid switch, needs `must_be: closed` instead of `min` and `max`.
- **No value is never a pass.** Overload, an open probe or a scope without a trigger fail a step that has a limit.
- `compute` takes the `id` of an earlier `measure` or `compute`, or `ID.ch1.vpp` of a capture. It calculates in base units.

## Sweeps, and what happens when a limit is not met

```yaml
  - id: load_regulation
    sweep: {i_out: [0.1, 0.5, 1.0]}
    steps:
      - set_load: {role: sink, mode: CC, level: $i_out, on: true}
      - wait: {seconds: 0.5}
      - id: vout
        measure: {read: dmm.vdc, min: 4.9 V, max: 5.1 V}
    on_fail: continue
```

A sweep repeats its steps for each value, and with several lists for each combination. Its results are called `load_regulation[i_out=0.5].vout`. A `compute` in the same round needs only `vout`; from anywhere else it needs the full name, in quotes.

`on_fail` at a step or sweep says what happens when a limit is not met:

- `stop` (the default): go to the teardown.
- `continue`: go on. The run is a `FAIL` all the same.
- `{retry: 2}`: read again, twice at most. Only for a step that reads; the record says that it passed on a retry.

It is about limits only. An instrument that does not answer ends the run whatever `on_fail` says.

## Guards

A guard is a reading that is watched during the whole run, from the first step to the end of the teardown:

```yaml
guards:
  - {read: fixture.t_board, max: 80, trip: THERMAL_TRIP}
  - {read: fixture.lid, must_be: closed, trip: INTERLOCK_OPEN}
```

If one trips, MetriDeck uses the **Safe State of the whole bench** at once, whatever the run is doing. Everything stays locked until each instrument is enabled again, and the verdict is `TRIPPED` with the word after `trip:`.

- A limit counts after two readings in a row (`readings: 2`), so that one wrong reply does not end an hour of testing. A `must_be`, a lost contact or an instrument that does not answer counts at once.
- A reading without a value trips as `SENSOR_FAULT`: a probe that has come off guards nothing.
- They are read every half second (`every_s: 0.5`). An I/O board is asked only as often as its description file says (`poll_s`, normally once a second), so two readings of it in a row take up to two seconds. If one is not read for 10 s, or for five times `every_s` if that is longer, it trips as `SENSOR_FAULT`. The record has the longest time between two readings of each.
- A run whose guard is not good at the start does not start.
- A guard can read an I/O board, a multimeter, a supply or a load, but not a scope.

> [!WARNING]
> **Guards are no safety device.** They are read by the program that carries out the plan. If that program ends, the MetriDeck service switches off what it had switched on. If it hangs without ending, or the PC freezes, nobody reads the guards. Where something can be damaged or someone hurt, use what works without the PC: the over-voltage and over-current protection of the supply, a thermal cut-off in the circuit, a board whose firmware [goes safe by itself](bench-io.md).

## On your instruments

```powershell
metrideck run buck.yaml --check                  # look for mistakes. Nothing is opened or switched
metrideck run buck.yaml --uut SN-001             # carry it out
```

If the plan switches anything, `metrideck run` says what, with the highest values of the whole plan, and asks once:

```text
5 V buck board, SN-001. This run will switch:
  rail     bench_psu, Kiprim DC310S      CH1, up to 5 V, up to 500 mA (untested model)
  fixture  fixture, Test board (Nucleo)  dut_power
Start? [y/N]
```

- `--yes` leaves the question out. A script without a terminal needs it, and so does `--json`. A plan that only measures starts at once.
- **"Untested model"** means that nobody has reported a check of this model with MetriDeck. Its commands are then known only from its manual or from programs of other people. Test such a supply or load by itself before a board hangs on it: switch it on and off with `metrideck psu` or `load`, with low limits and nothing connected that can break. `tools/bench_outputs.py` in the source code guides you through a thorough test.
- **The instruments belong to the run while it lasts.** Other programs, MetriDeck's window too, can read supplies, loads and I/O boards, but not change them. They do not get a scope, multimeter or LCR meter at all, so a [log](logging-storage-and-importers.md) of one of those cannot run beside it. Logs of other instruments can.
- If another program has an instrument at the start, the run waits for 10 s, then says who has it and ends. Nothing was switched then.
- Everything goes through the MetriDeck service, which switches off what the run had on if the run is killed or crashes. Without the service a run does not start.

**About once a second, and after every step, the run looks whether what it has switched on is still on.** If a supply, a load or the generator has gone off by itself (an over-current trip, or somebody at its front panel), the run ends as `ERROR`, even if every reading was good: nobody knows what the board did without power. So a plan cannot test yet that a supply trips.

If the service itself stops during a run, the run starts it again and has it switch off what was on. The verdict is `ERROR`.

**Sleep:** on Windows the PC does not go to sleep by itself during a run. Closing the lid or choosing Sleep still stops everything, and no guard is read until it wakes up; then the run trips. On Linux, start a long run with `systemd-inhibit metrideck run …`.

**The generator of the Hantek is not part of the Safe State.** A run switches its own off at once after a trip. If the USB cable of the scope is pulled while the generator is on, nobody can: the result then says that it may still be on, and you have to switch it off at the scope.

## How a run ends

| Verdict | Exit code | When |
| --- | --- | --- |
| `PASS` | 0 | Every limit was met |
| `DONE` | 0 | Nothing went wrong, but no step has a limit, so nothing was checked |
| `FAIL` | 1 | A limit was not met |
| `ERROR` | 2 | Something did not work: an instrument did not answer, a `wait_until` took too long, or something that the run had switched on went off or got out of its control |
| `TRIPPED` | 2 | A guard tripped |
| `ABORTED` | 130 | Ctrl-C. A second Ctrl-C is an Emergency Abort: the Safe State of the whole bench. `2` if another program used the Safe State |

However it ends, everything that the run has switched on is switched off: first by the teardown, in your order, then by MetriDeck, whatever is left. The last lines and the record say what became of each output. One that could not be confirmed off makes any verdict an `ERROR`, with its name: go and look at it. After a Safe State the teardown is left out, as everything has been made safe already. If that Safe State could not be confirmed, the result says so and for what: look at the bench.

Ctrl-C also ends a capture that waits for its trigger; a capture of a Fluke and one point of an LCR sweep are finished first.

## A simulated board

Simulated instruments know nothing of the board that the plan is for: the multimeter does not show what the supply gives. What a good board would make them read stands in a file of its own, and so do faults, to see that the plan notices them and that everything goes off:

```yaml
metrideck_sim: 1
readings:
  dmm.vdc: {is: 5.02, while: rail}            # 0 while the supply `rail` is off
  sink.current: {follows: sink.level}         # rail.volts, rail.amps, sink.level, or an output of a board
  fixture.t_board: 31
faults:
  - {at: soak, rail: ocp_trip}                # right before the step `soak`
  - {after_s: 300, fixture.t_board: {ramp_to: 95, over_s: 20}}
  - {at: vout, dmm.vdc: 4.2, for_s: 1}        # good again after a second
```

`metrideck run plan.yaml --fake --sim good_board.yaml` uses it; with `--check` it is only looked through for mistakes. Time is simulated, so ten minutes of waiting take a moment, and every run is the same. Without `--sim` the verdict of a simulated run means nothing.

| Of | Faults |
| --- | --- |
| a supply or load | `ovp_trip`, `ocp_trip`, `no_answer`, `cable`, `ignores` (it answers, but does nothing that it is told) |
| an I/O board | `cable`, `restart`, `hang`; for its next message only: `lost_command`, `lost_reply`, `late_reply`, `garbled_reply`, `wrong_reply`, `ignored` |
| another instrument | `no_answer`, `cable` |
| a reading | Another value, `no_value`, or `{ramp_to: 95, over_s: 20}`. An input of a board can also have a fault of its description file (`open`). An output of a board then stays like that whatever it is told, like a welded relay. It cannot be ramped, and takes no `follows` or `while` |
| `run` | `abort`, `emergency_abort`, or `safe_state` (from another program) |

`for_s` ends a changed reading, `no_answer` or `cable` again.

## From Python and `pytest`

`run_plan` does what `metrideck run` does, and returns the record:

```python
from metrideck.runner import run_plan

def test_a_good_board_passes(tmp_path):
    run_plan("buck.yaml", uut="SIM", fake=True, sim="good_board.yaml", runs_dir=tmp_path).assert_passed()

def test_goes_safe_when_it_overheats(tmp_path):
    run = run_plan("buck.yaml", uut="SIM", fake=True, sim="good_board.yaml", runs_dir=tmp_path,
                   faults=[{"after_s": 300, "fixture.t_board": {"ramp_to": 95, "over_s": 20}}])
    assert run.verdict == "TRIPPED" and run.trip.reason == "THERMAL_TRIP"
    assert run.outputs["rail.CH1"].state == "off"
```

- `assert_passed()` raises `PlanFailed`, a `CheckFailed`, with the steps that failed. Only `PASS` passes: a run that checked nothing (`DONE`) does not.
- `bind={"rail": "kiprim"}` and `bench="my_bench.yaml"` are `--bind` and `--bench`. `faults` come on top of those in the file.
- `run.step("vout").values[0].value` is a reading, `run.failed` are the steps that failed, `run.folder` is where the record is.
- `run_plan` returns however the run ends. It raises `PlanError` for mistakes in a file, and `DsoError` if the run cannot start. Ctrl-C first ends the run with everything switched off, and then your script, or `pytest`.
- **Without `fake=True` it is a real run, and it does not ask before it switches.** Under `pytest --metrideck-fake` every `run_plan` is simulated, whatever the test says.
- `ask(text, question)` answers `operator` steps with `True`, `False`, or `None` to stop. On real instruments a plan with such steps needs it; a simulated run can answer them itself. `on_event` gets each line of the journal as it happens.

In a CI system that knows nothing of Python, `--junit result.xml` writes the result as JUnit XML, and the exit code says whether it passed.

## The report of a run

After every run there is a `report.html` in its folder: the verdict, what went wrong, every reading with its limits, charts of sweeps and captures, what the guards have read, what became of the outputs, the instruments, and the plan itself. It is one file that every browser opens, without a network, so you can send it to somebody. Print it from there, or save it as a PDF.

```powershell
metrideck run buck_board.yaml --fake --excel              # report.xlsx, too: the same numbers, to filter and calculate with
metrideck run buck_board.yaml --fake --report failed      # only if the run did not pass; never: none
metrideck report --list                                   # the test runs stand at the end
metrideck report "2026-12-31_143000_5 V buck board_SN-001"    # both reports again, by the name of the run or its folder
```

- Captures that were moved or deleted since are named in the report, but not drawn. The links to those in the Library only work on this PC.
- At most 40 captures are drawn, those of failed steps first. The report says how many it left out.
- A report that cannot be written is a warning. The exit code says only how the run ended.
- `run_plan` writes none by itself. From Python: `write_html(run)` and `write_excel(run)` from `metrideck.records.run_report`.

## The record of a run

Each run has a folder in `Documents\MetriDeck\runs` (`--out` or `runs_dir` puts it somewhere else):

| File | What |
| --- | --- |
| `run.json` | The record: verdict, instruments, every step with its values and limits, what the guards have read, what became of the outputs |
| `journal.jsonl` | The same line by line, written as it happens. If there is no `run.json`, the run did not end properly |
| `plan.yaml`, `bench.yaml`, `sim.yaml` | The plan as it was, which instrument had which role, and the simulated board |
| `report.html`, `report.xlsx` | [The reports](#the-report-of-a-run), made from the record |
| `captures` | Captures and sweeps of a simulated run. Those of a real one go into the Library, as a group |

`RunRecord.load(folder)` from `metrideck.records.run_record` reads it again.
