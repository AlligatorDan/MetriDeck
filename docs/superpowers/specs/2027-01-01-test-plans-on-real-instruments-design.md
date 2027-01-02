# Test plans on real instruments: design

Date: 2027-01-01, first version. Status: **approved by the owner on 2027-01-01**, with the [three decisions](#decisions-of-the-owner) below. Steps 1 to 3 of
[building it](#building-it) are built; the bench is next. Roadmap: Phase 4, P4.1. It is step 5 of [test plans and the headless runner](2026-12-31-test-plans-and-runner-design.md), whose rules all stay as they are.

## In short

`metrideck run plan.yaml --uut SN-001`, without `--fake`, carries out a plan on the instruments of the bench. Most of what that needs
exists: the runner uses the same drivers as every other program. Until this design it only refused to start.

It should not simply stop refusing. On the real path, plans were tried for this design against a MetriDeck service with simulated instruments
behind it. A normal plan passes there, and everything goes off. But six things go wrong that the tests so far do not show, and two of
them give a wrong `PASS`. They are fixed first, then plans run on the bench with the owner, and only then is it released.

Supplies and loads are allowed from the start, like everything else. A model that has not been tested with MetriDeck is called "untested", before the run and in its record.

## What was found

With the code of `fix/bug-sweep` (`48b7465`), which has all of `main`, in real time. The service was a real one; supply, load, board and scope behind it were simulated.

| # | What was done | What happened | What should happen |
| --- | --- | --- | --- |
| F1 | A supply goes off by itself during a `wait` (its own OCP, or its front panel), and the last step reads something else | **`PASS`** | `ERROR`: the board had no power, so the reading means nothing |
| F2 | The generator is switched off at the scope during a `wait` | **`PASS`** | The same |
| F3 | Another program has the scope when the run starts | The run waits without end. A stop does not end that wait, so the first Ctrl-C does nothing | It gives up after a while, and says who has the scope |
| F4 | A stop while a capture waits for its trigger (`timeout_s: 8`) | The run goes on for 7.7 s, then ends as `ERROR`, "no trigger" | It ends within about a second, as `ABORTED` |
| F5 | A guard trips during the same capture | The supply is off after 1.1 s, the generator only after 7.6 s | The generator goes off as soon as the capture can be broken off |
| F6 | The service dies while a supply is on | `ERROR`, "may still be on", which is true. But nothing starts the service again, so the supply stays on until some program does | The run starts it again and has it switch off |

Two more:

- If MetriDeck's window takes the scope away from a run (**Override**), the service switches the generator off at once. The run notices only when it uses
  the scope again, and then says that the generator may still be on.
- If the generator cannot be confirmed off at the end, the run still closes its connection as if all were well. The service then does not
  try again, as it would after a crash.

Three were found by reading the code:

- `run_plan` without `ask` answers the plan's `operator` steps by itself. On simulators that is intended. On a real bench it would answer "Is the LED green?" with yes.
- If the service cannot be started, MetriDeck opens the Hantek over USB directly. Then nobody switches the generator off if the run dies.
- While the PC sleeps, no guard is read, and what is on stays on.

F1, F2 and the override also concern runs on simulators, which are on `main` already.

## Decisions of the owner

| | Question | Decision, 2027-01-01 |
| --- | --- | --- |
| Q1 | Does `metrideck run` ask before it starts on real instruments? | **Yes, if the plan switches anything.** It lists what it will switch, on which instrument, and the highest values, and asks once. `--yes` leaves the question out, and without a terminal `--yes` is needed. A plan that only measures starts at once |
| Q2 | When may a plan switch a real supply or load? | **Both from the start.** The draft wanted to refuse them until the Kiprim DC310S and the OWON OEL3015 had passed `tools/bench_outputs.py`. Nothing is refused for that reason. An untested model is named as such in the question, by `--check` and in the record |
| Q3 | Is `run_plan(...)` without `fake=True` a real run? | **Yes, as everywhere in MetriDeck's Python** (`open_instrument`, `Scope.open`), and without a question. But under `pytest --metrideck-fake` every `run_plan` is simulated, whatever the test says |

## Starting

What is checked before anything is switched, after the check of the plan itself:

1. **A person for `operator` steps.** `run_plan` needs `ask` for a plan that has them, unless it is simulated.
2. **The service has to be there.** A run never opens an instrument past it.
3. **Every instrument is free.** The run waits 10 s for each, then ends and names the program that has it. Ctrl-C ends that wait at once. Two runs that each
   wait for an instrument of the other therefore both give up. A supply, load or board that another program controls is refused now, not at its first step.
4. **The guards read well**, as today.
5. **The question** (Q1), last, because by then the serial number of each instrument is known:

```text
5 V buck board, SN-001. This run will switch:
  fixture  fixture, Test board (Nucleo)     dut_power
  gen      hantek, Hantek DSO2D15 CN123456  generator, up to 4 V
  rail     bench_psu, Kiprim DC310S         CH1, up to 5 V, 0.5 A   (untested model)
Start? [y/N]
```

Nothing of this is asked with `--check` or `--fake`. After a No, nothing was switched, no record is kept, and the exit code is 130.

**The instruments belong to the run while it lasts.** The Hantek, a Fluke and the OpenLCR do already. A multimeter with a YAML profile and a scope on
the network do not: another program could select another range between two steps. The run holds those, too. A log of other instruments goes on beside it; one of the
same instrument does not. The guide has to say so.

## While it runs

**What the run has switched on has to be on.** About once a second, and after every step, the run looks at each output that it has on: still
controlled by this run, and still on? If not, the run ends as `ERROR`: "rail.CH1 is off, and this run has not switched it off". That continues the rule
about lost control. If a guard reads that instrument, it looks first, as now. (F1, F2, override)

- The output engine and the I/O controller know this already, so those are not new questions to the instrument, except that a supply has to be
  asked for its state if nobody else does. The generator is asked with one short query, never in the middle of a transfer.
- An output without a way to report itself is left out: nobody can know.
- A plan that is meant to make a supply trip therefore ends as `ERROR`. Such a test needs a step of its own ("expect a trip"), which is not in this version.

**A stop reaches a step that waits.** The Hantek's capture can be broken off already (`check_cancel`); the run now uses that. Whatever a broken-off step says, a
run that was told to stop is `ABORTED`. A capture on a Fluke, and one point of an LCR sweep, are still finished first. (F4)

**After a trip or an Emergency Abort** the order is: the Safe State at once, as now; the running capture is broken off; the generator goes off without
waiting for the answer to the Safe State. The Safe State of the bench itself does not cover the generator, and stays that way. (F5)

**Guards that are not read.** Each guard records the longest time between two of its readings. If that is over 10 s, or over five times `every_s` if that is more, it
is a trip, `SENSOR_FAULT`: a guard that reads nothing guards nothing. The limit is longer than two failed readings of a slow meter take (3 s each). The
bench has to show whether it fits.

**The PC does not go to sleep by itself** during a real run: on Windows the run asks for that, and takes it back at the end. Whoever closes the lid or chooses Sleep still
stops everything. After waking up, the guards find the gap and trip. On Linux the guide says what to do.

**What guards cannot do** stays as written in the first design: if the program hangs, nobody reads them.

## The end

- **The service is gone** (F6): the run starts it again, once. The service knows what was left on and switches it off. What it confirms is `off`. The verdict is `ERROR` all the same.
- **The generator cannot be confirmed off:** the connection is dropped instead of closed, so that the service tries again, and the record says "may still be on".
- **The scope's cable is pulled while the generator is on:** nobody can switch it off, also not once the cable is back. This was tried, too. The record says "may still be on", and the
  result says: switch it off at the scope.
- **An Emergency Abort while the instruments are closed** is waited for and is in the result ([#99](https://github.com/AlligatorDan/MetriDeck/issues/99)).
- **The run's process is killed:** the service switches off supplies, loads, boards and the generator, as for any program. The scope's other settings stay as the plan had set
  them. The folder of the run has a journal and no `run.json`.

The record says for each instrument whether its model has been tested with MetriDeck (`tested_firmware`).

## Tests without hardware

The most useful result of the trial is its set-up: a real service, real connections and real time, with simulated instruments behind the service. The
test suite has the parts (`tests/service/io_rig.py`). A new `tests/runner/test_real_path.py` runs on it in CI:

- every row of "How a run ends" of the first design, on the real path;
- F1 to F6, the override, and a run that is killed, each written before its fix and seen to fail;
- two programs that want the same instruments;
- a guard whose readings stop.

The project's tests cannot reach a real port, USB or the network, so none of this can touch an instrument by accident.

## On the bench, with the owner

Nothing is wired but what the table says. The plans go to `tools/bench_plans/`, with the steps and a place for the results. Each run keeps its record.

Needed: the Hantek with a BNC cable from its generator to CH1, one Fluke, and the Nucleo, which still has the test program and has to be added to the instrument list. For B3 the LC1020E, a
resistor of 1 kΩ and a capacitor of 100 nF; for B5 and B6 a wire from pin D2 to ground ("lid closed").

| # | What | Expected |
| --- | --- | --- |
| B1 | Only measuring: Hantek and Fluke, nothing switched | `DONE` or `PASS`, no question, the scope's settings as before, captures in the Library |
| B2 | Generator to CH1, three frequencies, limits on Vpp and frequency. Then once with a limit that cannot be met | `PASS`; then `FAIL`, exit code 1. The generator is off both times |
| B3 | R and C measured with the LC1020E, then `examples/rc_filter.yaml` | `PASS`, and the corner where the two parts say |
| B4 | Ctrl-C during a wait, and during a capture without a trigger | `ABORTED` within about a second, generator off |
| B5 | LED of the Nucleo on, a guard on `lid`, then the wire is pulled | `TRIPPED`, LED off, everything locked until it is enabled again |
| B6 | LED and generator on, with the guard of B5, then the USB cable of the Nucleo is pulled | A trip for lost contact, generator off |
| B7 | Generator on, then the run is killed in the Task Manager | The service switches the generator off. This also closes the open check of `v0.5.1` |
| B8 | Generator on, then **Override** in MetriDeck's window | `ERROR`, generator off |
| B9 | Generator on, then the scope's USB cable is pulled | `ERROR`, "may still be on", and it is: switch it off by hand |
| B10 | B1 with guards, for 30 minutes, with MetriDeck's window open beside it | `PASS`. The longest gap of each guard is written down |

The generator goes only to CH1, or to the filter and CH1. The Mega is not used: it holds the owner's own tool.

**Supplies and loads** get a session of their own once they are there. `tools/bench_outputs.py` comes first, by custom and not because a run would refuse; then 5 V at 0.1 A from the Kiprim into the OWON, then a stop, a trip, and the
supply's own over-current limit (F1 on a real one).

## Building it

After `fix/bug-sweep` is merged, as both change the same files. Each step ends with something that works, tests first.

1. **The real path in CI** (built on 2027-01-01), with the tests that show F1 to F6. Runs on real instruments are still refused until step 3 is done.
2. **What the run has on is on, and a stop reaches every step** (built on 2027-01-01; F1, F2, F4, F5, override, #99).
3. **Starting and ending** (built on 2027-01-01): wait and refuse, the question, `--yes`, `ask`, `--metrideck-fake`, the service that is gone, no sleep, guards that are not read (F3, F6). From here on real runs are allowed, with supplies and loads.
4. **On the bench,** B1 to B10. What goes wrong there is fixed, and gets a test.
5. **The Kiprim and the OWON on the bench,** when they are there.

After step 4 the format of the plans is kept: what works then has to go on working, and the guide no longer says that it may change. Releases are up to the owner.

## Not in this version

- Guards inside the service, which would also work if the program hangs.
- A test that expects a supply to trip.
- Several boards at once, and the Run tab.
- Steps that go on with a run after the PC was asleep, or after an interruption.

## Risks

- **The first real supply or load may be switched by a plan before anybody has tested its profile.** Its limits, its over-current setting and its "off" are then only
  known from the manual. That is why the question and the record say "untested", and why the guide recommends `tools/bench_outputs.py` first.
- **A wrong `PASS`** is still the worst. F1 and F2 were two of them, found by trying, not by reading. So the real path gets every test that the simulated one has.
- **Looking at outputs once a second costs time** on a slow supply. The Kiprim's own test will show how much. If it is too much, the run looks less often, but always before a reading with limits.
- **The limits of 1 s, 10 s and five times `every_s` are estimates** until B10 and the supplies' session.
