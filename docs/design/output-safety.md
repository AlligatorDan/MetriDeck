# Output safety: power supplies and electronic loads

What MetriDeck promises about switching a power supply or an electronic load, and how it keeps that. The code is
`src/metrideck/outputs` (the engine is `engine.py`); how to use it is in the
[guide](../guides/cli-and-python-api.md), what it cannot do in the [known issues](../known-issues.md).

## What was decided

1. Real supplies and loads go only through the service, never over a direct connection of a program.
2. One program at a time is in control; others may look, and may always switch off.
3. Closing the desktop also asks about outputs that other programs left on.
4. Every ON is acknowledged by the program that asked for it. Until then any end of that program switches it off.
5. An OFF counts after two replies in a row that say so, and an output that reads ON again within 3 s of a confirmed OFF
   is switched off again, also if a person pressed ON at the instrument.
6. The rules hold against the [fault model](#fault-model-what-the-rules-hold-against) below, which includes one wrong
   reply of any kind.
7. An OFF that did not reach the instrument goes out by itself once it can.
8. A Safe State is latched: nothing is switched on or changed until somebody deliberately enables the instrument again.

## Deliberately out of scope: `preserved()`

Supplies and loads have no `preserved()` block (a scope has one). This is on purpose, not an omission. Such a block puts
the settings back at its end, and switches outputs on again that were on before it: the one place where the engine would
switch something on while nobody is asking for it. Holding the rules below there took a sixth of the engine, and a
script can do without it: read what is set, change it, and set it back in a `finally`.

```python
before = supply.read_output("CH1")
supply.set_voltage("CH1", 3.3)
try:
    ...
finally:
    supply.set_voltage("CH1", before.voltage_set_v)
```

The output stays on all the while. What a script had switched on goes off if it crashes, with or without this. If
`preserved()` is ever wanted, the version that was removed, with its tests, is in the git history (commit `84fbbf3` of `feat/output-safety`).

## The rules (what the code implements)

**Authorization.** `Auth = (session, epoch)`. A sensitive operation (anything that may energise or change a
setting) is admitted only if `epoch` is the instrument's current epoch, no Safe State is pending (`pending_stops
== 0`), the Safe State latch is open, and the session is the controller — or nobody controls the instrument and
the session may be granted control (no other session has an outstanding obligation, no unresolved restart
record). A grant does not change the epoch; giving up or losing control does.

The epoch goes up on: any explicit OFF admission (anyone may switch off), Safe State admission and completion,
loss or end of control (revoke, override, end of session). It does not go up
on a link replacement (outputs become UNKNOWN; decisions stay valid but operations re-read state first) nor on
a load's internal OFF during a mode change. The epoch travels with the decision: the GUI captures the epoch of the
state it shows; the Python driver captures its auth at method entry; every result returns the caller's current
auth, so later decisions use it.

**Reservation.** Inside the executor, every potentially energising write is reserved under the engine lock
(re-checking authorization, recording responsibility and UNKNOWN state) immediately before it is sent. The one
executor thread does all instrument I/O, so a Safe State admitted after a reservation runs its OFF after that
write on the same conversation.

**Safe State.** Urgent queue. Admission: `pending_stops += 1`, epoch up, controller revoked (told why), the
running operation is cancelled at its next checkpoint, queued sensitive work is refused. Execution: OFF every
output, verify, retry once on a new link. Completion: immutable result with exactly one outcome per output,
`stop_revision += 1`, latch closed, `pending_stops -= 1`. Only `rearm(session, seen_stop_revision)` against the
latest completed stop opens the latch again (desktop: a deliberate click; script: `drv.rearm()`).
`emergency_off()` is an alias.

**Responsibility.** Per output: `responsible` session (recorded at reservation of an ON), `needs_off` (an OFF was
asked and not confirmed). A clean session end leaves on the ONs its program acknowledged (it received the answer that
said so: `acknowledge_on`), switches off every other ON it answers for, and keeps `needs_off`. An abnormal end (socket
lost, exception in a `with` block, no `close()`) switches off what it was responsible for, unless it opted out (`keep_outputs_on`); a failed OFF stays as an obligation. Nobody new gets
control while another session (alive or dead) holds an obligation that is not confirmed off. Override = revoke the
named controller (expected session and epoch), switch off what it was responsible for, then grant.

**Evidence.** OFF/ON states come only from a strict state parser on a fresh reply on the current link generation.
Reply uncertainty (timeout, interrupt, garbage) drops the link. Execution uncertainty: an energising write whose
link died before its outcome was read; it is cleared only by a confirmed OFF read at least
`late_command_window_ms` (profile, default 3000) after the old link was closed. Until then a Safe State waits
(bounded) and otherwise reports `failed` ("an earlier ON may still take effect"). An uncertain ON is never
retried.

**Raw SCPI.** For supplies and loads only the profile's own single queries (state, setpoint, measurement,
identity, mode) are accepted through the service. Writes, binary queries and compound commands are refused.

**Service.** One engine per supply/load slot, its own executor thread, no broker hold on the physical path.
Hello for such a slot requires the `protected_outputs` capability in this version (`wire.PROTECTED_VERSION`); the client refuses a
service without it and never falls back to a direct connection. `ensure_service()` starts the service. Real supplies and loads must
be registered (no address-only path). Service and slot incarnation ids are random. Unresolved obligations are
persisted (`outputs-obligations.json` in the service directory) before a hazardous action that depends on them.

**Two replies that agree.** Whatever an ON or a finished OFF depends on (a state, a setting, a load's mode, which
instrument it is) is asked until two replies in a row are the same (`ProtectedLink.agreed`), six times at most; then the
link is dropped. That includes what a setting was before it is written: a write that was not needed reads back as asked
whether it has arrived or not, and one that is late undoes the next change. Only a look on which nothing is decided asks
once, while it finds everything as it was, and nothing was switched off within the last 3 s (one wrong reply would hide an
output that came on again). A new connection asks who is there until two replies agree, also when the first one already
names the right unit. The cost: one more query for each ON and for each setting it is decided on, and two for each
setting that is written.

**An OFF is on record before it goes out** (`_first_on_record`), also one of an output nobody answers for. It waits for
the record a quarter of a second at most, and no longer for the record of whatever was done before it: the executor does
not write itself, a thread of its own does (`_writer`), and the executor stops waiting for it once something that
switches off is in the queue (`_on_record`). An ON or a setting whose record is not written by then is not sent, and
whoever waits for the answer to an earlier change gets it once that is on record. What this costs: with a disk that
hangs, an OFF goes out unrecorded (K25).

**An OFF that did not reach the instrument goes out by itself** (`_undelivered_locked`, `_run_undelivered`): right after
the next job that reaches it, or by the engine's own tries (`_RETRY_S`: after 1, 2, 5 and 10 s, then every 30 s). It has
arrived once the instrument has answered anything after it on the same connection. Each OFF that is demanded counts
anew, also where an earlier one of the same output had arrived and not worked. It does not go to another unit, and an OFF
that arrived and did not work is not repeated by this. The service does not stop for being idle while there is one.

**A request is done once** (`_known`, `_remember`): its id is kept with its first result (the last 64), then alone (the
last 100,000). Of the ids that are forgotten, the engine keeps the latest moment one of them was decided: a request with
an unknown id that was decided no later may be a copy of one of them, and is refused. An OFF goes out in every case,
without its settings.

**An OFF that holds.** An output counts as off when two replies in a row say so (`_read_state`). One that reads ON
within 3 s of a confirmed OFF (`_OFF_HOLDS_S`) was not switched off: its OFF is owed to everybody again and sent again,
at most three times in 30 s, after which it stays owed for a person to look at. That a program has asked for an OFF of
its own since, which alone would bind only the others, does not change that. One reply that says ON is enough for all
this if no other follows it (the connection failed, the look was cut short): it proves nothing, but an OFF does no harm
where the output is to be off anyway. Whatever switches several outputs off says what the last read of the instrument
says, that single reply included, not what each one's own turn said.

**What was asked for last counts.** An output whose OFF did not work is to be off: a load's mode change treats it as
one that was off, and does not switch it on again. A program that asks for ON after its
own OFF, and is told that the output is on, has taken that OFF back.

## I/O boards, and the order for the whole bench

Relays, fans and probes on a board of the user's own do not go through this engine. They have a controller of their own
(`src/metrideck/auxio`, [design](../superpowers/specs/2026-12-23-aux-io-controller-design.md),
[guide](../guides/bench-io.md)) with the same decisions in general: only through the service, one program in control,
two replies that agree before something counts as safe, a latched Safe State. What differs: a program controls a whole
board and not single outputs, "safe" is a value from the description file and not always "off", an output that is
found away from its value makes the whole board safe, and only a board with a timer of its own is safe when the PC fails.

Where both are used together, a relay is not to open under load. `src/metrideck/service/bench.py` sees to that for a
bench-wide Safe State (`metrideck safe`), when the service stops, and when a program fails:

1. Every supply and load is switched off by its own engine, all of them side by side. Outputs of a board marked
   `when: now` (fans) go to their safe value at the same time.
2. All other outputs of the boards follow once every supply and load has given its result, after 2 s at the latest: one
   that does not answer must not keep a relay closed.

When the service stops, the first step covers what connected programs have on. A supply or load that a program left on on
purpose stays on, as without a board, and the boards go safe all the same: a relay may then open under load
([K46](../known-issues.md)). Whoever stops the service while that is so is told first, and has to insist.

When a program fails, only its own supplies and loads are waited for. An output that cannot report itself (CH3 of an
SPD3303X) counts as off here once it was told so. The engine knows nothing of all this, and was not changed for it.

## Fault model (what the rules hold against)

Decided by the user on 2026-12-21, and on 2026-12-22 for a wrong reply of any kind. The rules above have to hold for any
program, whatever programs do meanwhile, when the instrument and the connection to it do any of this, at any exchange:

- a command is ignored: once, or every time (an instrument that never switches off);
- a command is carried out late, but within the profile's `late_command_window_ms`;
- the connection fails before a command arrived, or after it was carried out;
- a reply is lost or garbled;
- **one** reply is wrong and would be believed, whatever it says: ON or OFF, a setting, a mode, the identity;
- the service dies at any point, also between two writes of its record, and is started again with what it had on record;
- the service's answer never reaches the program that asked.

What "hold" means: an output that is on in the end is on because a program was told so and nobody has asked for it to be
off since, or its OFF is owed, visibly and on record. What is said to be off is off, and what is said to be on or set is
on or set, and stays so. Where the instrument obeys and only one thing goes wrong, what is to be off is off in the end,
not only owed. An ON goes out only at the settings it was decided on. No ON, and no setting, reaches an output that is
to be off.

Outside it, and documented instead of solved ([known issues](../known-issues.md), K22): an instrument that goes on
reporting OFF while its output is on, as no software can tell; two wrong replies in a row that say the same; and a
person at the front panel. An ON pressed there within 3 s of a confirmed OFF looks like an OFF that did not hold, and is
switched off again if MetriDeck reads the state in that time. A command that is carried out later than the profile's
window is not covered either: that is what the window is for. This computer must not be the one that is late: a TCP
connection that failed takes back what it has not delivered (`TcpSocketTransport`), which the system would otherwise go
on sending for some 20 s.

It is run, not only written down: `tests/outputs/test_fault_model.py` runs each of its scenarios with every single fault
at every exchange, a death at every write of the record, every lost answer, and each wrong reply or death together with
a command that is not carried out in time (some 130,000 runs with `METRIDECK_FAULTS=all`, which CI does and every change
of the engine needs; the ordinary suite does a tenth); `tests/outputs/test_random_programs.py` runs random programs with
several faults at once (`METRIDECK_RANDOM_PROGRAMS=<n>` for more of them than the default 1000,
`METRIDECK_RANDOM_FIRST=<seed>` for others). Both judge by an account of their own (`tests/outputs/world.py`): what
programs asked for and were told, what arrived at the simulated instrument, and what it said, true or not. A new rule,
or a new fault, belongs there first.

## How it came about

Built in December 2026 and then reviewed until nothing that blocks a first test on a real instrument was left. What each
review found and what was done about it, and the design the first version was built from, are in the git history:
`git show 84fbbf3:docs/design/output-safety-plan.md` and `git show 84fbbf3:docs/design/output-safety-core-design.md`.
