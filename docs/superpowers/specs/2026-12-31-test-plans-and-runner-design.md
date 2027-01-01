# Test plans and the headless runner: design

Date: 2026-12-31, first version. Status: **approved by the owner on 2026-12-31**. Steps 1 to 4 of [building it](#building-it)
(everything on simulators) are built; plans on real instruments have [a design of their own](2027-01-01-test-plans-on-real-instruments-design.md). Roadmap: Phase 4, P4.1 and P4.2 (`v0.6.0`). P4.5 (reports), P4.3 (masks) and P4.4 (Run tab) get designs of their own and build on this one.

## In short

A **test plan** is a YAML file that says which instruments a board test needs, what to do in which order, and which
readings are good. `metrideck run plan.yaml --uut SN-001` checks the whole plan first, carries it out, switches off what
it has switched on, and leaves a **run record**: what was done and measured, when, on which instruments, and the
verdict. With `--fake` the same plan runs on simulators, which can be told to fail on schedule.

There is no new way to switch anything. Supplies and loads go through the output engine, boards through the I/O
controller, and the runner is one ordinary program among others, with the same rules.

## Decided already

By the owner, 2026-12-28 and before:

1. A guard trip and an Emergency Abort use Safe State, which stays latched until a person enables the instruments again.
   A failed step or a normal stop is an ordinary switch-off, and the next run can start at once.
2. No Turing-complete YAML.
3. Headless first; the Run tab comes last.
4. Supplies and loads are switched only through the output engine. A plan that would switch one from a plugin driver (K18)
   is refused before it starts.

By the owner, 2026-12-31:

| | Question | Decision |
| --- | --- | --- |
| Q1 | What does a guard trip make safe? | **The whole bench**, as the Safe State button does. One rule, and nothing is forgotten that feeds the board without being in the plan |
| Q2 | Can a plan call Python (`python_hook`)? | **Not in the first version**, maybe later. A plan stays a file that is safe to open and run from somebody else. Whoever needs Python uses the runner's Python API or `pytest` |
| Q3 | Where do the captures of a run go? | **Into the Library**, as a group, like a Capture all. Library, Analyse and `metrideck report --group` work with them at once |

## Goals

1. The same plan runs on another bench by changing which instrument plays which role, not by editing steps.
2. A mistake in a plan is found before anything is switched on.
3. However a run ends (passed, failed, aborted, crashed), what it switched on goes off, or MetriDeck says that it may not have.
4. What was not measured never counts as passed.
5. A run that ends badly still leaves a record of how far it came.
6. All of it works on simulators, including faults on schedule.

## Non-goals

- Conditions, loops over anything but a fixed list, variables, or arithmetic in YAML.
- Several boards at once, or steps in parallel. Guards are the one thing beside the steps.
- A PID controller, or guards that adjust something. (The "simple threshold rules" of the roadmap, such as a fan that follows a
  temperature, come after the first version: until then the firmware or a fixed fan value has to do.)
- Being taken for a safety device. For anything that could cause harm, a hardware cut-off is still needed.

## The plan

```yaml
metrideck_plan: 1                 # version of the format
name: 5 V buck board
roles:
  rail:    {is: supply, channel: CH1, max_volts: 13, max_amps: 1.5}
  sink:    {is: load, max_amps: 1.2}
  scope:   {is: scope}
  dmm:     {is: meter}
  fixture: {is: io, uses: [dut_power, t_board, lid]}

guards:
  - {read: fixture.t_board, max: 80, trip: THERMAL_TRIP}
  - {read: fixture.lid, must_be: closed, trip: INTERLOCK_OPEN}

steps:
  - id: power
    set_output: {role: rail, volts: 12, amps: 1.0, on: true}
  - id: relay
    set_io: {role: fixture, dut_power: on}
  - id: warm_up
    wait_until: {read: dmm.primary, min: 4.9, timeout_s: 5}
  - id: load_regulation
    sweep: {i_out: [0.1, 0.5, 1.0]}
    steps:
      - set_load: {role: sink, mode: CC, level: $i_out, on: true}
      - wait: {seconds: 0.5}
      - id: vout
        measure: {read: dmm.primary, min: 4.90, max: 5.10}
      - id: ripple
        capture: {role: scope, channels: [1], check: {ch1.vpp: {max: 0.05}}}
    on_fail: continue

teardown:
  - set_load: {role: sink, on: false}
  - set_output: {role: rail, on: false}
```

**Roles.** A step names a role, never an instrument. By default the role `rail` is the instrument with the id `rail`;
`--bind rail=kiprim` or a bench file (`--bench mybench.yaml`: `metrideck_bench: 1` and `bind: {rail: kiprim}`) says otherwise. `max_volts`,
`max_amps` and `max_watts` are the plan's own ceiling: a step above it is a mistake in the plan. `supply` and `load` have
to have at least one.

A ceiling is about what the plan sets, not about what flows: `max_watts` of a supply is checked against volts times amps, and
each mode of a load needs the ceiling of its own level (CC `max_amps`, CV `max_volts`, CP `max_watts`). CR needs `max_volts`
and one of the others, and is checked at the highest voltage.

**Steps.** Exactly one action each. First version:

| Action | What it does |
| --- | --- |
| `set_output`, `set_load` | Settings and switch of a supply or load, through the engine. An ON names the settings it expects, and the runner fills them in from the plan |
| `set_generator` | The Hantek's generator |
| `set_io`, `run_io` | Outputs and actions of a board, by the names, values and units in its description file |
| `set_scope` | Channels, timebase, trigger. Restored at the end (`preserved()`) |
| `wait`, `wait_until` | A fixed time; or until a reading is within limits, with a mandatory `timeout_s` |
| `measure` | One reading, with `min`, `max` or `must_be`. Without limits it is only recorded |
| `capture` | A capture into the Library, with checks on it as in `scope.check` |
| `lcr_sweep` | The sweep of the OpenLCR |
| `compute` | `ratio`, `difference` or `product` of two results of earlier steps, with limits: efficiency and load regulation need nothing more |
| `operator` | `do: Connect the probe`, answered with done; or `ask: Is the LED green?`, answered with passed or failed |

`log_window`, `check_mask` and `python_hook` of the roadmap come later (a log beside a run can be started by hand until then).

`set_scope` has the names of `metrideck set` (`ch1: {scale: 2}`, `timebase: {scale: 500u}`), `lcr_sweep` those of `metrideck lcr
sweep`. A Fluke captures, but a plan cannot set it up.

**Readings** are named as in `metrideck log`: `dmm.primary`, `scope:ch1.freq` becomes `scope.ch1.freq`, `rail.CH1.voltage`,
`fixture.t_board`. Values take the same suffixes as the CLI (`500u`, `1k`), and a unit (`50 mV`), which
then has to be that of the setting or reading. Every value is the text that was written: YAML's own guesses (`010` is 8) do not happen.

**Sweeps** repeat their steps for each value of a fixed list, or for each combination of several lists. `$i_out` stands for
the whole value, never for part of a text. The runner writes a sweep out in full before it starts, so the number of steps is
known, `--check` shows them all, and each result has its values in its name: `load_regulation[i_out=0.5].vout`. More than
10,000 steps are refused. A step without an `id` is called by its number: `#3`. A `compute` finds a result of its own round by its
`id` alone; one of another round needs the full name, in quotes.

**`on_fail`** of a step or sweep: `stop` (the default: go to the teardown), `continue`, or `retry: 2`. A retry is for readings
only. A step that switches is never repeated by itself, as nobody knows what became of the first try. A step that passed
only on a retry says so in the record. `retry` and `continue` at a step that has no limits are refused: they would do nothing there.

**Units.** A limit with a unit is compared in base units. One without a unit is in whatever the reading is in. A limit with a unit on
a reading whose instrument never says its unit (`dmm.primary` of the XDM1041) is refused; the named functions of a multimeter
(`dmm.vdc`, `vac`, `idc`, `res`, `freq`) select what they read and have one. `compute` works in base units. A held display of a Fluke, and
an open or unstable reading of the OpenLCR, are no value.

**Settings that an instrument does not take** end the run as an `ERROR`: the plan would measure something else than it says. The level
of a trigger and the offset of a channel may differ by a tenth of a division, as the Hantek has them only in steps.

**Only `on_fail: continue` is about failed limits.** An instrument that does not answer, a refused ON, or a Safe State from
somebody else ends the run whatever `on_fail` says.

**A run that no longer controls what it has switched on** ends as an `ERROR`: a board that hangs or has restarted, or a supply
that somebody has taken over, has been switched off without the run, and no reading after that means what the plan says. If a
guard reads that instrument, it looks at once, and lost contact is a trip.

### What is refused before anything is switched on

`metrideck run --check plan.yaml` does this alone, and every run does it first:

- an unknown key, action, role, reading, channel or unit; a key given twice; a missing `timeout_s`; an `id` given twice;
- a role that is bound to nothing, to the wrong kind of instrument, or two switching roles on one output;
- a supply or load from a plugin driver (K18);
- a setting above the ceiling of its role or the limits of the instrument's profile;
- a value outside what the board's description file allows;
- a supply, load or I/O output that is not named in the plan's roles;
- anything in the teardown that does not make safe: an ON of a supply, load or generator, a measurement, a sweep;
- an `operator` step when nobody can answer: no terminal, or `--json`. On `--fake` it is answered with "done" or "passed".

Then the runner connects to everything, and a run in which one instrument is missing, or a guard reads a fault, does not start.

## How a run ends

| Ending | Verdict | Exit code | Outputs |
| --- | --- | --- | --- |
| Every check passed | `PASS` | 0 | Teardown, then what is still on goes off |
| A limit was not met | `FAIL` | 1 | The same |
| An instrument or the plan failed, or a `wait_until` ran out of time | `ERROR` | 2 | The same |
| Ctrl-C, or stopped by a person | `ABORTED` | 130 | The same. A second Ctrl-C is an Emergency Abort |
| Guard trip | `TRIPPED` | 2 | Safe State, latched |
| Emergency Abort, or a Safe State from anywhere else | `ABORTED` | 130; 2 if the Safe State came from somewhere else | Safe State, latched |

- A run with no check in it cannot be `PASS`: it is `DONE`, exit code 0, and says that nothing was checked.
- A reading without a value (overload, `open`, `stale`, invalid) in a `measure` with limits is a `FAIL` with its reason,
  as in `scope.check`. In a guard it is a trip (`SENSOR_FAULT`).
- A `wait_until` that runs out of time is an `ERROR`, unless the step says `on_timeout: fail`.
- A teardown that did not manage to switch something off makes any verdict an `ERROR` that names the output.

**The teardown** of the plan sets the order. After it, the runner itself switches off what this run has switched on and is not
confirmed off: loads and supplies first, then boards to their safe values, as the bench's Safe State does. After a Safe State
the teardown of the plan is not carried out: everything has been made safe already, and is locked. A plan cannot leave
something on. (A cooling fan that is to go on needs "on" as its safe value in the board's file.)

## Guards

A guard is a reading of an I/O board, meter, supply or load, with a limit. They are read from the start of the first step to
the end of the teardown, in a thread of their own, each board and instrument at its own pace (`every_s`, 0.5 s by default).

- A board is not asked twice: the service reads it all the time anyway, and the guard looks at that view and its age.
- A limit counts after two readings in a row beyond it (`readings: 2`), so that one wrong reply does not end an hour of testing. The
  same reading of a board, seen twice, is one. A lost contact and an open interlock count at once: `readings` is 1 for a `must_be`, and
  an instrument that does not answer is no reading at all.
- In simulated time, which passes only when the run waits, they have no threads: the run lets them look whenever one is due. So
  every simulated run is alike.
- At a trip the guard asks for the Safe State itself, on a connection of its own. It waits for no step. Then the running step
  is told to stop.
- A guard on an instrument that a step is using for long (a Fluke, a deep capture) cannot be read meanwhile. The plan check refuses
  a guard on a scope or on a Fluke that also takes captures.

**What guards cannot do.** They run in the program that carries out the plan. If it dies, the service notices the lost connection and
switches off what the run has switched on. If it lives but hangs (a frozen PC, a debugger), nobody reads the guards, and the
service does not notice today. Only what is outside helps: the board's own timer, the supply's own OVP and OCP, a
hardware cut-off. The guide has to say so. Guards inside the service would be better here. They are a larger change to the part
that must not fail, so they are not in this version; the format of the plan does not need to change for them.

## The run record

One folder for each run in `Documents\MetriDeck\runs`: `2026-12-31_143000_5 V buck board_SN-001`, with

- `journal.jsonl`: a line for each event as it happens, written through at once. If the PC dies, this is what there is.
- `run.json`: the result, written at the end. A folder with a journal and no `run.json` is a run that did not end properly, and
  is shown as such, never as passed.
- `plan.yaml`: the plan as it was, with its SHA-256 in the record; and `bench.yaml` with the binding of the roles, which `--bench` takes again.

`--junit FILE` writes the result as JUnit XML, too: each step is a test case, and so is the run as a whole; `FAIL` is a failure, `ERROR`, `TRIPPED` and `ABORTED` are errors.

`run.json` has a `format` number and holds: name, UUT, operator, start and end with UTC offset, MetriDeck's version, `simulated:
true` on `--fake`; model, serial number and firmware of each instrument; each step with its values, limits, unit, verdict,
attempts and times; what each guard read (first, last, lowest, highest); what became of every output at the end; the files of
captures and sweeps. Captures and sweeps go into the Library with the run's id as their group. Those of a simulated run stay in the folder of the run
(`captures`): made-up waveforms do not belong among real ones.

The journal is written by a thread of its own, so that a disk that stalls does not hold up a run that has something switched on.

It is a class of its own, `RunRecord`, in `metrideck.records`, without Qt. P4.5 makes its HTML and Excel reports from this class
alone, so a report can be made again later from the folder.

## Simulators and faults (P4.2)

`--fake` gives every role a simulator of the model it is bound to, or of a default for its kind. All of them share one virtual
clock: a soak of ten minutes takes no time, and "at 312 s" is exact. (`open_instrument(..., fake=True, clock=...)`
passes one in.)

A simulated instrument knows nothing of the board under test: a simulated DMM does not show what the simulated supply gives.
So what it reads comes from a **simulation file**, `--sim good_board.yaml`, never from the plan:

```yaml
metrideck_sim: 1
readings:
  dmm.primary: {is: 5.02, while: rail}        # 0 while the supply is off
  sink.current: {follows: sink.level}
  fixture.t_board: 31
faults:
  - {at: "load_regulation[i_out=1.0]", rail: ocp_trip}
  - {after_s: 300, fixture.t_board: {ramp_to: 95, over_s: 20}}
  - {at: relay, fixture: cable, for_s: 1}
  - {at: warm_up, run: abort}
```

**Readings** are a value, or `follows` a setting (`rail.volts`, `rail.amps`, `sink.level`, a board's output). With `while` they are 0
unless that supply, load or output is on. `no_value` is a reading without a value. Those of a board are set in its simulator, the others
take the place of what the simulated instrument says, and only once it has answered.

**Faults** happen `at` a step or a round of a sweep (right before it does anything, once), or `after_s` seconds. `for_s` ends a wrong
reading, `no_answer` or `cable` again.

| Of | Faults |
| --- | --- |
| a supply, a load | `ovp_trip`, `ocp_trip` (off, and held off), `no_answer`, `cable`, `ignores` (it answers, and does nothing that it is told) |
| a board | `cable`, `restart`, `hang`; and once, to the next thing it is sent: `lost_command`, `lost_reply`, `late_reply`, `garbled_reply`, `wrong_reply`, `ignored` |
| any other instrument | `no_answer`, `cable` |
| a reading | another value, `no_value`, `{ramp_to: 95, over_s: 20}`; of a board also the faults of its file (`open`) and `nan`. An output of a board then does that whatever it is told: a relay that is welded |
| `run` | `abort` (a person stops it), `emergency_abort`, `safe_state` (from somewhere else) |

Each fault is a note in the record as it happens. Without `--sim`, a run on simulators says that its verdict means nothing. A record of a
simulated run is marked in every output, and a copy of the simulation file is in its folder (`sim.yaml`).

From Python and `pytest`:

```python
from metrideck.runner import run_plan

def test_goes_safe_when_it_overheats():
    run = run_plan("buck.yaml", uut="SIM", fake=True, sim="good_board.yaml",
                   faults=[{"after_s": 300, "fixture.t_board": {"ramp_to": 95, "over_s": 20}}])
    assert run.verdict == "TRIPPED" and run.trip.reason == "THERMAL_TRIP"
    assert run.outputs["rail.CH1"].state == "off"
```

`run.assert_passed()` raises `PlanFailed`, a `CheckFailed`, with the steps that failed, which makes a plan a test in `pytest` with one line.
Ctrl-C ends the run first, and then the script: otherwise `pytest` would go on with its next test.

## Parts

`src/metrideck/runner/`, without Qt, each part usable and tested by itself:

| Module | Task | Needs |
| --- | --- | --- |
| `fields.py` | YAML in which every value knows its line; numbers, units, limits | nothing |
| `plan.py` | Read it into frozen dataclasses, with the line number in every error | `fields` |
| `expand.py` | Write out sweeps, fill in values | `plan` |
| `bind.py` | Roles to instruments, and what each can do there; bench files | `plan`, the registry, profiles |
| `actions.py` | One small class for each action: what it says, and whether that can be done | `bind` |
| `check.py` | All of that together: everything that is wrong with a plan, at once | all above |
| `guards.py` | The thread that reads and trips | drivers, `bench_safe_state` |
| `opened.py` | The instruments of a run: opened once each, read, switched, switched off | the public drivers only |
| `steps.py` | One function for each action: carry it out, judge what was read | `actions`, `opened` |
| `run.py` | Order, `on_fail`, abort, teardown, verdict | all above |
| `faults.py` | Simulation files | the simulators |
| `api.py` | `run_plan`, and what `metrideck run` shares with it | all above |
| `junit.py` | `RunRecord` to XML | `RunRecord` |

`metrideck/records/run_record.py` holds the record and its journal, `cli_run.py` the command. `RunRecord` and `run_plan` have
to be enough for the Run tab: progress comes as the same events that go into the journal.

**Anti-goal:** a second safety mechanism. If the runner needs a rule about switching that the engine or the I/O controller
does not have, the design has to be looked at again.

## Building it

Each step ends with something that works, tests first.

1. **Plan and `--check`** (built on 2026-12-31): format, sweeps, binding, all refusals including K18. No instrument is switched yet.
2. **Runner on simulators** (built on 2026-12-31): actions, `on_fail`, teardown, verdicts, exit codes, `RunRecord` with journal, `--json`, `--junit`.
3. **Guards and faults** (built on 2026-12-31): shared clock, simulation files, trips, Emergency Abort. Tests for every row of "How a run ends", and for
   each fault at each step of one plan: whatever happens, every output is off, or the record says that it may not be.
4. **Python API, guide, examples** (built on 2026-12-31): `run_plan`, [a guide](../../guides/test-plans.md), two plans in `examples/` that also run in CI.
5. **On the bench** ([its own design](2027-01-01-test-plans-on-real-instruments-design.md), which allows supplies and loads from the start), with the owner: the Hantek and its generator, the OpenLCR or a Fluke, and the Nucleo, without a supply
   or load. A run that passes, one that is aborted, one whose board is unplugged. Supplies and loads follow once the Kiprim DC310S
   and the OWON OEL3015 have passed their own bench test (from about 2027-01-05).

## Risks

- **The format is what users keep.** After the first release a plan has to go on working. Hence the version number, the refusal of
  everything unknown, and few actions at first: adding one is easy, changing one is not.
- **A verdict that is wrong without anybody noticing** is the worst that can happen here. Hence: no value is never a pass, a run
  without checks is not `PASS`, a missing `run.json` is not `PASS`, simulated runs are marked everywhere.
- **Loads and supplies are untested on real units.** Steps 1 to 4 do not need them, and step 5 starts without them.
