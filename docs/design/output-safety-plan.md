# Output safety core: implementation plan and progress

Design: [output-safety-core-design.md](output-safety-core-design.md) (Astra's review, 2026-12-20).
User decisions (2026-12-20): real supplies and loads only through the service; one program in control at a
time; an explicit OFF inside `preserved()` stays off; closing the desktop also asks about outputs other programs
left on. Smaller choices as Astra suggested. No interim v0.3.2 release.

Branch `feat/output-safety`. The old switching code in the working tree is replaced, not extended. Nothing of
the new path is advertised (README, help, release notes) until step 9.

## Concrete rules (what the code implements)

**Authorization.** `Auth = (session, epoch)`. A sensitive operation (anything that may energise or change a
setting) is admitted only if `epoch` is the instrument's current epoch, no Safe State is pending (`pending_stops
== 0`), the Safe State latch is open, and the session is the controller — or nobody controls the instrument and
the session may be granted control (no other session has an outstanding obligation, no unresolved restart
record). A grant does not change the epoch; giving up or losing control does.

The epoch goes up on: any explicit OFF admission (anyone may switch off), Safe State admission and completion,
loss or end of control (revoke, override, end of session), and a stale snapshot never restores. It does not go up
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
said so: `acknowledge_on`), switches off every other ON it answers for, and keeps `needs_off`. An abnormal end (socket lost, exception in a `with` block, no `close()`) switches off what it was
responsible for, unless it opted out (`keep_outputs_on`); a failed OFF stays as an obligation. Nobody new gets
control while another session (alive or dead) holds an obligation that is not confirmed off. Override = revoke the
named controller (expected session and epoch), switch off what it was responsible for, then grant.

**Evidence.** OFF/ON states come only from a strict state parser on a fresh reply on the current link generation.
Reply uncertainty (timeout, interrupt, garbage) drops the link. Execution uncertainty: an energising write whose
link died before its outcome was read; it is cleared only by a confirmed OFF read at least
`late_command_window_ms` (profile, default 3000) after the old link was closed. Until then a Safe State waits
(bounded) and otherwise reports `failed` ("an earlier ON may still take effect"). An uncertain ON is never
retried.

**Restoration (`preserved()`).** Snapshot held by the engine. Finish: if the snapshot is stale (epoch moved,
control lost, latch) no restoration writes at all, only conditional cleanup; else three phases: confirmed OFF on
every participating output, restore and verify every setting, then (normal exit only) ON for what was on, and
if an ON fails, OFF what this restoration switched on. Unreportable outputs are never re-enabled automatically.
No nested scopes. The body's exception is never masked.

**Raw SCPI.** For supplies and loads only the profile's own single queries (state, setpoint, measurement,
identity, mode) are accepted through the service. Writes, binary queries and compound commands are refused.

**Service.** One engine per supply/load slot, its own executor thread, no broker hold on the physical path.
Hello for such a slot requires the `protected_outputs` capability in this version (`wire.PROTECTED_VERSION`); the client refuses a service without it
and never falls back to a direct connection. `ensure_service()` starts the service. Real supplies and loads must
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

**What was asked for last counts.** An output whose OFF did not work is to be off: a load's mode change and a
`preserved()` block treat it as one that was off, and do not switch it on again. A program that asks for ON after its
own OFF, and is told that the output is on, has taken that OFF back.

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

## Steps (each ends green: full suite + examples)

- [x] 1. Spec tests: independent simulator (`metrideck/outputs/sim.py`) with trace and fault hooks; bounded
      exhaustive model of the rules above (`tests/outputs/test_model.py`).
- [x] 2. Compiled protected profile (`metrideck/outputs/profile.py`): limits per bound, strict state and setpoint
      parsers, declared read-only queries, identity check, OWON per-model limits. Shared result validator.
      N14, N16–N18.
- [x] 3. Protected link (`metrideck/outputs/link.py`): no hidden reconnect, link generations, identity on every
      open, reply/execution uncertainty. TCP, serial, VISA interrupted-send tests.
- [x] 4. Engine (`metrideck/outputs/engine.py`): sessions, authorization, executor, status, apply, Safe State,
      responsibility, override, rearm. Against the simulator; Hypothesis stateful tests.
- [x] 5. Engine: preservation, conditional cleanup, retirement recovery, durable records.
- [x] 6. Service ops + thin client (`metrideck/outputs/client.py`), capability negotiation, urgent connection,
      operation ids, restart tests. Hidden until 7.
- [x] 7. Cut over slots, Python API (`SupplyDriver`, `LoadDriver`), fakes, CLI, datalog. Remove old switching
      code from `scpi_profile.py`, `slots.py`, `server.py`, `client.py`.
- [x] 8. Desktop: panel on authoritative results, rearm, closing state machine (fence, reconcile, ask, also
      other programs' outputs), CH3 acknowledgement.
- [x] 9. Remove leftovers, compatibility tests, docs (API guide limits section, help, release notes, known issues).

## Progress notes

(Newest last. Each entry: date, step, what is done, what is next.)

- 2026-12-20, steps 1–2: `outputs/sim.py` (17 tests), `tests/outputs/test_model.py` (189k states, rules hold;
  each of four weakened rules is caught), `outputs/profile.py` (51 tests) compiled at profile load time; OWON
  identity narrowed to SPE6103; new profile key `late_command_window_ms`. N16's decoder is `decode_results`.
  N14 moves to step 8 (desktop rewrite), N17 to step 7 (CLI rewrite). Docs for profile writers (idn_match and
  every limit now required) wait for step 9. Unrelated: `tests/datalog/test_runner.py::
  test_overrun_reschedules_without_burst` failed once under load (63 ms over a 50 ms tolerance), passes alone.
- 2026-12-20, steps 3–4: `outputs/link.py` (11 tests incl. a real TCP server that hangs up), `outputs/engine.py`
  (38 deterministic tests incl. N1/N2/N11/N19 races via `sim.hook`; Hypothesis state machine, 300 examples, which
  catches a planted latch bug and a planted late-ON bug). Hypothesis found a real hole: a confirmed explicit OFF
  ended the responsibility for an ON lost on the wire, which could still land. Fixed: explicit OFF waits out the
  late window, and only an OFF with nothing on its way discharges responsibility. An operation whose ON went out
  just before a Safe State reports `Interrupted`. Full suite 4792 passed.
- 2026-12-20, step 5: `begin_preserve`/`finish_preserve` (16 tests: three phases, explicit OFF stays off, stale
  snapshot writes nothing, ON failure in phase 3 switches back off), obligation records + `inherited` recovery
  (4 tests: record before ON, cleared once off, other unit left alone and changes refused, Safe State resolves).
  If anything in a block needs restoring, every output in scope goes OFF first (as before); an unchanged block
  writes nothing. Retirement recovery moves to step 6 (it is the same durable record, keyed by endpoint).
  Full suite 4813 passed.
- 2026-12-20, step 6: `ScopeService(protected_outputs=True)` gives every supply/load slot an `OutputEngine`
  (off by default until step 7 flips it and removes the old path). Hello needs protocol 2 and
  `protected_outputs: 1`; the reply adds `protected_outputs/1`, the session, service and engine incarnations and
  the view. Ops `out_view/status/query/apply/apply_load/safe_state/rearm/acknowledge_off/override/
  begin_preserve/finish_preserve/end`; the old `scpi_*` switching ops are refused on such a slot and
  `scpi_query` goes to the engine (profile's own queries only). A dropped connection ends its session
  abnormally; `out_end` ends it as asked. `outputs/client.py` (`OutputClient`): keeps the last auth, refuses a
  service without the capability, sends Safe State on a second connection bound to its session (`urgent_for`,
  same PID only). `outputs/wire.py` (results both ways), `outputs/records.py` (`outputs-obligations.json`, keyed
  by model@endpoint, atomic replace, retried while Windows holds it; an unreadable file is set aside as
  `.corrupt`). Wire errors carry `revision` (latched), `results` (SafeStateError) and `value_error`. A retired
  protected slot serves its sessions until they end, then closes its engine; stopping the service ends live
  sessions abnormally, so what can't be confirmed off stays on record. Engine additions: `query`,
  `acknowledge_off` (CH3-like outputs: a person's word after OFF was sent; pulled forward from step 8 because
  otherwise a CH3 left on record blocks the supply for good), `session_alive`, and the record is counted as
  sent only once written (a failed write keeps the ON from going out, and the next sync retries). Tests:
  `tests/service/test_protected_outputs.py` (31), `tests/outputs/test_records.py` (3), 5 more engine tests.
  Known for step 9 docs: the engine binds a slot to the first unit it sees, so a swapped unit at the same
  address is refused until the service restarts. Full suite 4851 passed.
- 2026-12-20, step 7: every supply/load slot now has an engine (the `protected_outputs` switch is gone), and
  the old switching code is removed: `scpi_safe_state/switch_off_own/take_control/release_control`, the
  controller and per-output bookkeeping in `slots.py`, the controller fallbacks in `server.py`, the matching
  `RemoteScpiTransport` methods, and the supply/load half of `ScpiProfileDriver` (now meter-only, 1832 -> 870
  lines; constructing it for a supply/load raises and `open()` routes to the engine). New
  `outputs/driver.py`: `SupplyDriver`/`LoadDriver` over an `OutputClient` (through the service; `direct` and
  unregistered instruments are refused) or, for `fake=True`, a `LocalBackend` on a simulator with its own
  engine and virtual clock. Decisions send `epoch: "now"` so the service captures the authorization as the
  request arrives. Engine: `release` (control ends only when nothing this session answers for may be on) and
  `set_keep_outputs_on`; ops `out_release`, `out_keep`. CLI (N17): `psu off`/`load off` without a channel is an
  ordinary OFF per output; Safe State is `psu safe`/`load safe` and prints how to rearm; new `psu rearm`,
  `psu confirm-off --ch CH3` (the person's word for an output that cannot report), `load rearm`; `--off`
  combined with settings sends OFF first. Desk panel (interim, until step 8): meter drivers no longer get
  output calls, and a Safe State clicked while the panel is busy goes out at once on the engine's urgent
  connection (`OutputDriver.urgent_off`). Tests: `tests/outputs/test_driver.py` (15),
  `tests/drivers/test_profile_safety.py` (24, replacing the two old `test_output_safety.py` files), the
  desk-panel Safe State tests and the bundled-profile tests now run on the simulator; tests whose property the
  engine/link suites already cover (late answer after Ctrl+C, readback mismatch, wrong IDN) were removed.
  `tests/desk/test_output_safety.py` (40) is skipped until step 8 rewrites it. Known for step 9 docs: supply or
  load drivers from plugins are not under the engine. Full suite 4717 passed, 49 skipped; examples 7 passed.
- 2026-12-20, step 8: the supply/load panel shows only the engine's view (`_Output` wraps an `OutputView`; a lost
  service connection keeps the last view, marked stale, as "UNKNOWN (was ON at ...)"; an OFF or Safe State that
  never got there keeps the output "may be ON"). Every click carries the epoch of the view it was made on
  (`Auth(session, epoch)`, `renew=True`): if anything that matters changed since, it is refused and the panel
  shows what is true now ("not done: python switched CH1 off ... click again"). The panel's own OFF and its
  letting go move the epoch by one; a click queued behind them is carried over only when the epoch moved by
  exactly that step (`_bumping`). Switching on or Apply with nothing read yet reads first. Safe State goes at once
  on the engine's urgent connection (no second Safe State after the queue); afterwards a latch row shows who did
  it and `Enable outputs again` (rearm against the revision shown); ON and Apply are disabled while latched. CH3:
  "UNKNOWN (ON sent)" / "(OFF sent: look at it)" and a `Confirm OFF` button (`acknowledge_off`), also after a Safe
  State, which cannot confirm it. Another program in control is shown (from the engine view the service
  publishes under `outputs`; the status bar's controller comes from there too); Override goes through the engine
  (expected controller and epoch as shown); Ask to release says a script cannot be asked. N14: Apply sends only
  the boxes a person changed, nothing if none; a level alone carries the mode it was read in (`expected_mode`).
  Closing (window): fence every panel (only OFF, Confirm OFF and looking go in), a fresh look at each supply/load
  after what it was doing has ended, then the question, listing other programs' outputs with name and PID;
  Yes sends an ordinary OFF to everything on (no Safe State, so nothing stays latched for other programs), waits
  in sight, warns and stays open if anything may still be on, then asks for a person's word on CH3-like outputs
  and records it. Cancel, a failure or a No to a later question unfences. Not done: the closing does not hold
  other programs back while it asks (what they switch on after the question stays theirs, with their
  obligations); removing an instrument from the deck still only says what it leaves on. Engine views gained
  `responsible_session`, `responsible_pid` and `controller_pid`; `LocalBackend(pid=)` for tests. Leftovers for
  step 9: `unreported_outputs`, `note_switched_off`, `emergency_off_through_service`. Tests:
  `tests/desk/test_output_safety.py` rewritten on one simulated instrument and engine (48). Full suite 4765 passed,
  9 skipped; examples 7 passed.
- Step 9: leftovers removed (`unreported_outputs` in the panel and deck, `note_switched_off` and
  `emergency_off_through_service` in the driver). `metrideck status` reads the controller from the engine view and
  adds what needs attention (Safe State under way or in force, outputs on or possibly on and who switched them on,
  outputs waiting for `confirm-off`, a blocked instrument); test in `tests/outputs/test_driver.py`. `metrideck`
  exports the new errors and `SupplyDriver`/`LoadDriver`. Compatibility is covered by
  `tests/service/test_protected_outputs.py` (old client, old service, raw and old switching ops refused) and the
  LAN-sharing test. Docs: API guide (outputs section rewritten for the engine, plus "What software cannot
  promise"), troubleshooting, writing profiles (`idn_match`, every limit, `late_command_window_ms`, plugins not
  under the engine), desktop help, release notes, known issues K16-K20.

## Review of the rework (Astra, 2026-12-20): 26 findings, fixed in three batches

- Batch 1 (Critical): an ON counts as possibly on its way from its reservation (recorded so before it goes out)
  until a read shows that very ON landed; ON is not sent to an output that already reads ON, so that read is
  evidence (C1, C6). A failed ON check leaves the output UNKNOWN and answered for (`_Output.answered()`, one
  predicate for release and admission). A setting write that fails after it went out is in doubt: changes and
  ON are refused until the window has passed, and then what was seen is stale (C5). Recovery after a restart
  counts the window from the restart for records that were in doubt, and for every output that cannot report
  itself (C2). The Safe State latch is recorded with the obligations (pending at once, final at the end) and
  restored on restart; a pending one is done again; rearm is recorded before it counts (C3). `preserved()`
  refuses a snapshot outside the profile limits and checks again before writing back (C4). Outputs that cannot
  report themselves: an OFF settles them only if sent a window after the last ON; explicit OFF and Safe State
  send it again after waiting (M2). Safe State sends OFF to every output first, then verifies each. Tests:
  `tests/outputs/test_late_effects.py`, plus recovery, preserve, records and service tests.
- Batch 2 (engine and service): Override switches off what the other program answers for (owed from its
  admission, so a clean close meanwhile does not drop it) and hands control over only once all of it is
  confirmed off: `OverrideResult.granted` / `.open` (H3, H4). An OFF nobody answers for that is not confirmed
  (a failed one, or one to an output that cannot report itself, e.g. CH3 after a Safe State) blocks every
  change until it is off or a person confirms it (H5). An OFF is owed from its admission (H6) and goes out even
  when its settings are refused or not the caller's to change; the refusal is raised afterwards (H7). Stopping
  the service fences changes and ends every open session (switching off what it answers for) while the engines
  still run, before connection threads are joined (H8). `preserved()` switches off what the block switched on
  if restoring fails before its first phase, and rolls back phase 3 on any error (H12). A Python decision
  "now" carries how long it waited behind another request (`decided_ago`): anything that changed meanwhile
  makes it stale (H1). The urgent connection needs a per-session key (never published) and does Safe State and
  `out_view` only; a client whose urgent connection is lost opens a new one, then uses the main one (H11, H13).
  A clean end is on record before it returns (M1). A change that times out before it starts is cancelled, one
  that has started is `UncertainExecution` (M5). Operation ids are bound to their request; a Safe State answer
  is decoded strictly (M6). Also: rearm and override can carry the engine incarnation seen; a profile query must
  be a single query; a live change stops if the setting that must go down does not; a retired slot's engine
  must have stopped before another is made for that instrument. Tests: `tests/outputs/test_control_and_ends.py`
  and service tests.
- Batch 3 (driver, desktop, Mediums, docs): the panel carries a decision over only the epoch change its own OFF
  or release made, as the engine reports it (`transition`), never one somebody else made meanwhile (H2). The
  panel's Override message says "NOT taken from …" and names what is to be confirmed when control was not
  handed over (H4). An OFF the driver could not confirm leaves that output "may be ON" in `output_state()`
  until it is looked at again (H9). The panel adopts what the service publishes, newest view first by `seq`,
  and an assessment that could not reach the service leaves the outputs "may be ON (it can no longer be looked
  at)" (H10). Safe State runs on a thread pool of its own, and closing a connection goes to a worker thread
  (H11). `preserved()` counts a block as having changed something if it switched an output off or left one owed
  off (M4), and refuses to switch an output back on whose saved settings are empty (M3). Docs: registration
  before opening, CH3 confirmation after every Safe State, `OverrideResult.granted`, the latch across restarts,
  waited decisions; `psu status` lists switch-only outputs (L1). K21 records that a failed Override does not
  reserve the instrument for whoever asked. Tests: `tests/desk/test_output_safety.py` (review findings),
  `tests/outputs/test_preserve.py`, `tests/outputs/test_driver.py`, `tests/drivers/test_cli_datalog_desk.py`.

## Second review (Astra, 2026-12-20, on 74dc3a2): NO-GO, fixed in four groups

- Group 1 (timing and doubt): an ON is pending from its reservation (on record as such) and in doubt from when
  it went out, so a slow look or record before it no longer uses up the window (C1). A read never ends the
  doubt about an ON; only an OFF sent once the ON can no longer land does (C6). An ON whose own report said OFF
  marks the output `contradicted`: its OFF is then no proof, and after the next OFF it needs a person's word
  like CH3 (`OutputView.contradicted`, `needs_word()`; Confirm OFF on every output in the panel). A setting
  write is on record before it goes out (`settings_uncertain` in the obligations), so a restart keeps the doubt;
  `preserved()` waits it out and looks again before it restores and switches on; a setting that already has
  the value is not written again, and one whose readback did not move stays in doubt (C5). An ON in doubt
  counts as live: supply settings change in the live order and a load's input goes off before its mode
  changes (C7). Tests: `tests/outputs/test_doubt_and_timing.py`.
- Group 2 (decisions): a decision "now" is stamped when the call is made; its age is measured up to the moment
  it goes out (inside the socket lock) and counted back from when the service read it (C9). The contract is
  `protected_outputs/2`: hello needs the urgent key and engine incarnation, "now" needs `decided_ago`, rearm
  and override need `expected_incarnation`, a confirmation needs the `generation` of its OFF (H19, M8). Every
  owed OFF records who demanded it (`off_owed_to`): one demanded by a Safe State, Override, recovery or a
  clean-up is a barrier for everybody until confirmed, the program in control too (H5). Each demand is a new
  `off_gen`; a confirmation of an older one is stale (H14). An Override is granted only if the epoch it was
  admitted at still holds (`OverrideResult.why`), and rearming keeps the revision on record so revisions are
  never reused (M8). Tests: `tests/outputs/test_decisions.py` and the group 2 service tests.
- Group 3 (records, ends and timeouts): the obligations and the latch are written by one `_sync_obligations`,
  one write at a time, each of the state as it is when it starts, so an older write never lands after a newer
  one; the service writes both in one file update (`on_state`, `ObligationStore.save_state`). The executor
  writes before it completes a job, so a Safe State, an Override or a clean end is reported only once it is
  on record (H15, M1). Rearm writes "enabled again" first, outside the engine lock, and only then unlatches.
  A failed write is said: `StopResult.record_error`, the view's `error`, an end raises; until a write works
  nothing more is admitted (OFFs still are). A `preserved()` block tracks what its program switched on in it;
  a stale finish, a finish given up on, and a program that ends inside a block switch that off (and what it
  switched off and on again), if the program still answers for it; a restoration cut short while switching
  back on switches off what it switched back on (H12). A timed-out OFF is never taken back; a timed-out
  Override is not granted, a timed-out begin opens no block, and a timed-out finish restores nothing or
  switches nothing back on (H16). Every `OutputClient` request, waiting for the connection and the hello
  included, has an end-to-end deadline (`deadline_s`, 150 s); a Safe State reply carries the view, so the
  driver reports it without the main connection (H17). Tests: `tests/outputs/test_records_and_ends.py` and
  the H17 service tests.
- Group 4 (boundaries and the desktop): request ids are kept whole (1 to 64 printable characters), a longer
  one is refused except by an OFF or a Safe State, which go ahead without it, and the client checks that a
  Safe State answer is about its own request (C8). The service admits an OFF before it checks the rest of the
  request (numbers, mode names, the decision) and raises the refusal afterwards; the engine refuses non-numbers
  as `ValueError` (H20). `checked_stop_from` validates the envelope first and never raises (M11). The driver
  treats an output with a change on its way as unknown (M7). Profile queries are one query on one line, raw
  queries may not carry control characters, and the profile's own text is what is sent (M9). A retired slot
  keeps waiting for its engine to stop, then goes; service shutdown logs an engine that did not stop (M10).
  The CLI reports `to_confirm` and `record_error` and says what to confirm before it raises (L1). The panel
  closes its connection in one place (`_close_when_idle`), never on the GUI thread and never while a Safe
  State it admitted still needs it (H18); it shows the first published view (without deciding on it), treats
  a failed look or an instrument error before closing as "may be ON" for whatever it did not see, and runs a
  queued Safe State on the urgent threads (H10). Tests: the group 4 tests in `tests/service/`,
  `tests/outputs/`, `tests/drivers/test_cli_datalog_desk.py` and `tests/desk/test_output_safety.py`.

## Third review (Astra, 2026-12-21, on 6041116): report lost, findings recovered from its reproductions

The review's report was never written (the provider stopped the run); its reproduction scripts were kept, and
what they showed is fixed in two batches.

- Batch A (engine): an output that reads OFF while an ON to it may have gone out and was never seen to land is
  `contradicted`, as one whose own readback said OFF: a report that never followed that ON is no proof, so a
  lost ON ends with a person's Confirm OFF (a Safe State says `unconfirmed`, a restart stays blocked until then).
  A load's mode is not changed while an ON of its input is in doubt (refused), and a mode it already has is
  not written. A supply's settings change in the live order whenever the output may be on, also together with
  an OFF that is not proven. A setting that cannot be read back is in doubt for the window. An ON is checked
  again after its record is written, just before it goes out (a Safe State admitted, control lost or the caller
  gone meanwhile: nothing is sent). A caller that stops waiting (`_wait`, a timed-out `finish_preserve`) gives
  the job up: it stops at its next step, and an OFF still goes out without what was to follow it. An OFF or a
  Safe State, once admitted, cannot be cancelled through its future. Every OFF demand is a new `off_gen`, and
  one demanded by two programs is a barrier for both. `preserved()`: an ON in doubt or one made in the block is
  a change; a restoration that fails before everything is off switches off what the block switched off and on
  again; a restoration cut short just after an ON is not reported as done. A rearm that cannot finish (its
  program ended, the service is stopping) writes the latch back. An abnormal end that switched off says its
  record failed. After a restart the executor starts only once the inherited latch and obligations are known.
  A Safe State answer with an impossible time confirms nothing. Tests: `tests/outputs/test_doubt_holds.py`.
- Batch B (service, client, desktop): an OFF goes out also when its numbers are far out of range or its epoch
  is not a number (both refused afterwards). A decision "now" also carries `decided_at`, the program's own
  `time.perf_counter()`: the service uses it when it is earlier than `decided_ago` makes it, so the time a
  request spent getting there counts too (any difference larger than a request can take means another
  computer's clock, and is ignored). Decision times are `perf_counter` throughout (Windows' `monotonic` ticks
  every 15.6 ms, too coarse to order a decision and a change by). Every request says how long it is still waited
  for (`expires_in`); the service waits for the engine no longer than that, so a change whose program stopped
  waiting is taken back if it has not started, and stops at its next step if it has. A Safe State is admitted
  for a session that has just ended (its urgent connection may be all that is left of it). A confirmation
  needs the engine's incarnation as well as the OFF's generation (`expected_incarnation`; the panel sends that
  of the view it showed). Clients never replace a newer view of an engine with an older one (a late Safe State
  answer), and a change's result updates the output in `last_view`, so a default confirmation is about the
  program's own last OFF. Closing the client is bounded by its deadline. The panel decides an Override only on
  its own look (it looks first otherwise), asks about every output when its last look failed, and says when a
  Safe State could not be put on record. `--json psu safe` reports its result even when closing fails after it.
  Tests: the review 3 tests in `tests/service/test_protected_outputs.py`, `tests/desk/test_output_safety.py` and
  `tests/drivers/test_cli_datalog_desk.py`.

## Fourth review (Astra, 2026-12-21, on e5308e0): NO-GO, fixed in three batches

The checks were in the right places but not at the last moment: a read, or a record write, between the last
check and the write left room for a Safe State, a timeout or a lost control to be overtaken. So there is now one
check, `_may_send`, made under the engine lock right before every write that is not an OFF, with nothing that can
block between it and the write.

- Batch 1 (engine): `_may_send` (caller still waiting, its deadline not passed, nothing changed since it was
  decided, its program still in control) comes after the record write and the last look before an ON, and
  after the record write before every setting and mode; a refusal undoes the reservation. A timed-out OFF says
  whether a setting had already gone out with it. A restoration changes nothing about an output whose OFF is
  not proven (contradicted, or one that cannot report itself and has settings): its settings stay as they are,
  it is not switched back on, and the report says it may still be ON. A restoration that switched outputs back
  on writes its record and then decides, under the lock, between its outcome and its caller's timeout: a caller
  that gave up first gets them switched off, one that waited gets the outcome. An ON seen to land is no longer a
  reason to doubt a later OFF (`on_seen_at`). Numbers too large for a float refuse the settings, not the OFF; the
  future of an OFF whose settings were refused cannot be cancelled. A Safe State request id is remembered per
  session also after the session ended (bounded), so a retry is answered, not done again. A rearm is written
  first and decided in memory under the same record lock, with nothing written between: the record and the
  memory agree without a repair write, and a Safe State meanwhile wins. Tests:
  `tests/outputs/test_send_gate.py`.
- Batch 2 (wire and service): `protected_outputs/3`. Every request says when it was decided (`decided_at`)
  and until when it is waited for (`deadline_at`, both the program's `perf_counter()`, and `expires_in` from
  when it went out); the service takes the earlier deadline (the absolute one only when `decided_at` shows the
  same computer's clock), so the way to the service counts. A change, an Override, `preserved()`, a rearm or a
  confirmation without valid timing is refused, and one whose time ran out before it arrived is refused before
  anything is done; the deadline goes with the job to `_may_send`, and to the confirmation's own job. An OFF
  goes out whatever its timing fields say (refused afterwards). Each change's result carries the whole view it
  was taken in (`ApplyResult.view`), and clients take it only in `seq` order, so a late Safe State answer or a
  repeated request's first answer never replaces a newer view; `with_output` is gone. A `generation` given
  without its `incarnation` is refused by the client and the local backend. The transport waits in slices no
  longer than what is left of the deadline, and sends within it. A Safe State answer with an unprintable time
  is a failed answer, not an exception. Tests: the review 4 tests in `tests/service/test_protected_outputs.py`
  and `tests/outputs/test_send_gate.py`.
- Batch 3 (desktop): **Confirm OFF** is bound, when the panel paints, to the generation and engine incarnation
  it shows (`_confirmable`, GUI thread); a click uses that, never what the worker adopted since. **Override**
  is decided on the panel's own last look (`_own_view`), kept apart from published views: a controller seen only
  in a publication makes it look first. A Safe State's record error travels with its own completion and is
  said also when an OFF failed. A look that fails before closing marks every output stale (UNKNOWN). (H5, the
  rearm, is in batch 1.) Tests: the review 4 tests in `tests/desk/test_output_safety.py`.

## Fifth review (Astra, 2026-12-21, on 9aabe75): NO-GO, fixed in three batches

- Batch 1 (engine): the last check moved into the link. `ProtectedLink.write(cmd, before=...)` paces first, then
  calls `before()` (`OutputEngine._last_check`, which is `_may_send` under the engine lock), then writes: the
  pacing sleep no longer comes between the check and the write. A refusal (`_NotSent`) sends nothing, leaves the
  link as it is, and undoes the ON reservation (`_unreserve`) or the pending setting without putting it in doubt.
  A rearm is now decided in memory first and then written, under `_persist_lock`, with no other write in between;
  until the write is done it shows latched and admits nothing (`_rearm_unwritten`), and if the write fails it is
  latched again. So a rearm never writes "enabled" after a Safe State has won: a Safe State that comes while it
  is written comes after it, latches again, and says so if its own record cannot be written. What is said of an
  OFF (a refused setting with it, a restoration) is what is known of it (`off_outcome`): "switched off" only where
  the instrument confirmed it. A verified setting or mode updates the readings the next view shows, and makes the
  earlier measurements unknown; settings in doubt make the readings unknown. Tests:
  `tests/outputs/test_last_moment.py`.
- Batch 2 (service and clients): a request's time is read whole or not at all. Every request that is waited for
  must carry `decided_at`, `deadline_at` and `expires_in` as readable numbers; the deadline is the earlier of
  `deadline_at` and `expires_in` from its arrival. The service listens only on 127.0.0.1, so a program's
  `time.perf_counter()` is the service's own clock (it is system-wide on every platform we run on): the old
  150 s window, which took an old decision for another computer's clock and gave it a fresh budget, is gone, and
  a decision dated after its arrival or a deadline before its decision is refused as impossible. An OFF with a
  time it cannot read still goes out, alone. A rearm checks its deadline under both locks before it decides, so
  one that waited past it for the record changes nothing. A restoration's wait is counted from after it was
  admitted, its completion is decided against its deadline as well as its caller, and a session that ends while
  its restoration is undecided switches off what that restoration switched back on, even with
  `keep_outputs_on` (it was never complete). Both backends compare and take a view and its authorization under
  one lock (`SeenViews`), and an authorization never goes back to an older epoch: a rearm or Override answered
  late no longer replaces a newer one. Tests: `tests/service/test_timing_and_order.py`.
- Batch 3 (panel): every view the panel gets, from its own looks or from what the service publishes, is put in
  one order against the newest shown (`_adopt`), the first own look included; whether anything may be decided is
  apart from that (`_own_view`: the panel has looked itself). A click is about what the GUI thread last painted
  (`_painted`, `_painted_controller`, `_confirmable`), never about what the worker has taken and not yet painted:
  ON, Apply and the load's equivalents bind the painted epoch (another program's settings change moves it),
  "Enable outputs again" the painted Safe State revision and engine, Override the controller the label names
  (and looks first if the panel's own last look saw another), Confirm OFF the painted OFF generation. What a
  button showed is taken when it goes down (`_on_press`), and a click whose basis changed before release is
  refused and said (`_held`). A Safe State asked for before the panel connected reports its own record error,
  taken from its own result (`OutputDriver.urgent_off`), not from what the driver last had. Tests: the review 5
  tests at the end of `tests/desk/test_output_safety.py`.

## Sixth review (Astra, 2026-12-21, on af05069): NO-GO, fixed in three batches

- Batch 1 (engine): nothing follows an explicit OFF until it is proven off (R4). An OFF sent with settings or a
  mode (`_off_before_settings`) raises `UncertainExecution` when the output's own report cannot prove it (it read
  OFF while an ON was on its way), says it may still be ON, and changes nothing else; a load whose input reads on
  again after its OFF is not changed either, and an explicit OFF is never followed by an automatic ON. What a
  status read finds while a setting write may still land is not kept (`_keep_readings`), and when that doubt ends
  (`_settle_doubts`, `_settings_settled`, a restoration) the readings become unknown until the next read (R5). A
  write becomes irrevocable at its last check: from there until the transport has it, `_handoff` is held, and
  what stops a write (a Safe State, an OFF, an override, a caller giving up) takes it first, so it is admitted
  either before the check (nothing is sent) or after the write (it comes after it on the wire). A write that
  hangs is waited for at most `_HANDOFF_WAIT_S` (R8). A rearm opens the latch, and issues the authorization it
  returns, only once it is written: everything decided while the view still said latched is stale (R11). Tests:
  `tests/outputs/test_proven_first.py`.
- Batch 2 (engine and service): a restoration is retired on every path it ends by (`_retire_restoration`: done,
  nothing to do, refused, cut short, or cancelled before it ran), so the end of its session switches off only what
  a restoration that is still undecided may switch back on; an unchanged block, or an OFF and a fresh ON after it,
  is no longer undone by a clean end (R3). An ON that was reserved in a block and then not sent is taken out of
  the block's `energised` again (only if this reservation put it there), so a restoration does not power-cycle
  the other outputs for it (R7). An Override carries its absolute deadline into the engine: past it before it is
  admitted, nothing is changed; past it before control is handed over, control is not handed over, while what it
  admitted to switch off in time still goes off; its wait is counted from after its admission (R9). Tests:
  `tests/outputs/test_restorations_end.py`, and the R9 case at the end of `tests/service/test_timing_and_order.py`.
- Batch 3 (panel and window): a supply's setpoint boxes and a load's mode and level are painted from the view they
  are decided on (`_paint_settings`, `_paint_load_settings`), publications included, in the one order every view
  is put in; a box the person typed over stays as typed. A read that finishes after a newer view was shown no longer
  paints its own older settings. ON (and Input ON) needs the painted view to say the settings, and refuses while a
  typed value is not applied: it would go on at what is not shown (`_settings_shown`, `_load_settings_shown`) (R1).
  What a button is about is bound once per physical press, mouse or keyboard (`_Gesture`, an event filter), not on
  every `pressed` signal: a drag off the button and back onto it is the same press, and a press that comes up
  without a click leaves nothing behind (R2). The window's Override question is the panel's
  (`override_question`): about the program the panel would take control from, which is passed back unchanged, and
  refused if the program, engine or epoch painted changed while the question was open (R6). An engine the panel's
  own looks have moved on from is retired: its late publications are ignored; a publication from an engine the
  panel has not looked at itself is not taken, marks what is shown as unknown, and makes the panel look (R10).
  Tests: the review 6 tests at the end of `tests/desk/test_output_safety.py`.

## Seventh review (Astra, 2026-12-21, on a588cf5): NO-GO, fixed in three batches

- Batch 1 (engine): a restoration that is given up on, or refused as stale, owes the OFF of what its block
  switched on from the moment that is decided (`_submit_preserve_cleanup`), so an end of its session before the
  cleanup runs, clean or not, still switches it off (S4). An OFF with settings is refused for an output that
  cannot report itself (its OFF is never proven), and an output that read off after its OFF but reads ON again
  before the settings is not changed and is answered for again: its OFF owed, its program responsible
  (`_answered_again`) (S5). A view shows no settings or measurements while a setting write may change them (on its
  way, being verified, or in doubt), and a setting that takes effect for a job whose decision is no longer current
  makes what was decided since stale (`_setting_changed_late`) (S7). Letting go of control, ending a session and
  stopping the service also wait for a write past its last check, and an end switches off an ON still on its way
  or reserved by a job of its still running (`_Job.switching_on`): its program was not told it is on, so it did not
  leave it on. A write is irrevocable once it passed its last check; `_handoff` makes whatever stops it wait until
  the transport has it, at most `_HANDOFF_WAIT_S`: past that, the stop is admitted while the write may still be
  on its way, and comes after it (S8). An ON to an output that already reads ON is not counted as switched on in
  its block (S10). Tests: `tests/outputs/test_owed_through_ends.py`.
- Batch 2 (an ON carries what it was decided on): an ON may carry the settings the person saw (`expect_volts`,
  `expect_amps`; for a load `expected_mode` and `expect_level`), and the engine reads them back right before it
  switches on, in the same job: if one differs by more than half its tolerance, nothing is switched on
  (`_as_decided`, `StaleDecision`). This closes the timing gaps between the panel's view and the engine's (an ON
  queued behind an Apply, a late Apply completion, a write still being verified) in one place, whatever the order
  of publications (S1, S2, S7). The panel sends the settings its boxes show, which must be the painted ones
  (edited or not), and repaints once an Apply's edits are settled. Contract `protected_outputs/4`. Tests:
  `tests/outputs/test_on_as_shown.py`, `tests/service/test_on_as_shown.py`, panel tests in
  `tests/desk/test_output_safety.py`.
- Batch 3 (the panel, and measurements): before its own first look, a publication from another engine than the
  one shown is not taken either (which of the two is newer is not known): the outputs are "may be ON" and it
  looks (S3). A look at an unfamiliar engine is repeated on its next publication once the last one has ended,
  failed or not (`_looking`, no longer once per engine) (S11). A measurement belongs to the state it was taken
  in: the engine drops it when the output may switch or is seen to have switched (`_Output.switches`), and the
  panel paints readouts only from the view painted with the state, blank after a failed read (S9). A press is
  held by the inputs that went down on the button: only their release ends it, focus loss ends a key's, and
  hiding or disabling the button ends it; a release is handled in the event filter, so a click it makes is
  known to be a person's, and one whose press was cancelled is refused instead of being taken for a click from
  code (S6, S12).

## Eighth review (Astra, 2026-12-21, on 1c830a7): NO-GO, fixed in three batches

- Batch 1 (engine): whether an ON that a job sent is one its program left on is decided once the job has ended
  (`_after_job`), not by the end of the session guessing while it runs. A job that fails after its ON went out
  (`_Job.switched_on`) leaves that output in `_Session.untold`: its program was told it was cut short, not that
  it is on, so any end of that program switches it off (T8); a later result for that output tells the program,
  and takes it out again. A job whose program ended while it ran has what it switched on, and what its program
  answers for again, switched off by the service right after it (`<cleanup>`); an ON it never sent changes
  nothing, so an earlier ON its program was told of stays on at a clean end (T9). A session is kept while a job
  of its runs, and a view of an output answered for by a program that has gone, or a view that cannot be made,
  never stops the executor (T6). A block that restores nothing owes its OFF in the same lock as the step that
  ends it (snapshot found stale, or restoration cancelled) (T1). An OFF with settings changes nothing if the
  check that orders the settings reads it live: it is answered for again (T2). A refused ON records the settings
  it read, so the view shows them (T12). Tests: `tests/outputs/test_told_or_off.py`.
- Batch 2 (ON at exactly what is shown): the engine's check of an ON's expectation is no longer half the profile's
  tolerance (a write's check, which let 0.006 A pass for 0.001 A shown) but `_SHOWN_RESOLUTION` (half the last
  digit the desktop shows): the panel sends what the engine itself read, so an unchanged setting is equal (T3).
  An ON button binds, when it goes down, what its boxes show along with the decision (`_on_token`), and an
  Apply settles only the edits it sent (`ctrl["rev"]`, `_load_rev`): a box typed in again since, even to the same
  value, stays the person's (T5). The box and the check round alike, as Qt does, and a setting outside what the
  box can hold is never taken as shown (`_shows_as`) (T11). A view says whether an ON of an output can be checked
  (`OutputView.on_checkable`: its settings, or for a load its mode and that mode's level, can be read back); the
  panel does not offer ON where it cannot, says why, and keeps OFF (T13). Tests: `tests/outputs/test_on_as_shown.py`,
  panel tests in `tests/desk/test_output_safety.py`.
- Batch 3 (the panel): a key let go that did not go down on the button is not passed to Qt at all (Qt clicks on
  any Space release while the mouse holds a button down) (T4), and a release handled inside another one's click
  leaves that one marked as a person's (`physical` is restored, not cleared), so its click is refused if its
  press was cancelled meanwhile (T10). Before its own first look, once two engines have published, neither is
  taken until a look of its own says which one it is talking to (`_unsettled`): a later view of either does not
  settle it (T7). A look that ends well settles the conflicting publications it was asked for (`_looked_at`, by
  engine and view sequence): the same one again changes nothing, a newer one is looked at again (T14).

## Ninth review (Astra, 2026-12-21, on 6fb4205): NO-GO; round 10 replaces patching with one model

Nine rounds had fixed findings where they were found, and each review found the next one beside them. A second
design consult (Neon) traced U1-U10 and the rounds before to a few causes: ownership and session ends decided on two
threads with gaps between a job's end and its result, a last check before a write that checks less than admission,
ownership spread over flags with nothing that says which ON is meant, a tolerance where any tolerance straddles a
rounding boundary, and the panel's "which engine" state spread over seven fields on two threads. Round 10 removes
those causes, one step at a time, each committed green:

- Step 1 (an ON at exactly the setting read): `_as_decided` compares with numerical noise only
  (`_SAME * max(1, |value|)`); `_SHOWN_RESOLUTION` is gone. Any tolerance lets a change through on either side of a
  rounding boundary (0.0004 A read and shown as 0.000 A, 0.0006 A by the click, shown as 0.001 A) (U1). The panel
  sends the very values the engine read, so an unchanged setting is equal; a script has to pass what the
  instrument reports (`result.output.v_set`), not the value it asked for, which the instrument may have rounded.
  A refused ON records every setting it read. A load found in another mode than the one decided on records that
  mode and that mode's level (`_note_mode`), and the panel shows a mode whose level is not known as that mode, not
  the old one at the old level, with nothing to switch on at until its level is read (U2). Tests: round-10 tests
  in `tests/outputs/test_on_as_shown.py` and `tests/desk/test_output_safety.py`.
- Step 2 (which engine the panel is looking at): the panel's seven fields for it (`_own_view`, `_retired`,
  `_looking`, `_unsettled`, `_doubted`, `_looked_at`, and the split between `_adopt`, `_take_published` and
  `_looked`) are one state machine without Qt, `desk/engine_tracker.py`: unverified (no look of its own yet; views
  of one engine shown), verified (its own last look's engine; its views shown) and conflicting (another engine
  published: nothing published is shown, the engine looked at before included, and what is shown stays stale) (U7).
  A look takes what it is to settle when it starts, right before it asks the engine, and settles only that, as it
  ends, on the worker thread; a view another engine published after it started keeps the conflict, and the panel
  looks again after the operation (`_look_again_if_wanted`), but not after a look that failed (the next view
  published, or a click, looks again) (U8, S11). A click decides only on the engine the last good look saw, with
  nothing unsettled and nothing stale (`EngineTracker.may_decide`). `tests/desk/test_engine_tracker.py` explores
  every state reachable in 12 events (three runs of the service, views published, repeated and delayed, looks that
  end well or fail) against four rules, and finds a violation in each earlier bug put back (U7, U8, S11, T7).
- Step 3 (the races, tested before they are fixed): `tests/outputs/test_interleavings.py` runs program A's ON on
  the real engine and, at one of four points of that job (the ON reserved and on record, not yet sent; the read
  after it went out; the job's result made; the record written after it), one event: A ends cleanly, abnormally,
  abnormally with `keep_outputs_on`; A's caller stops waiting (with a clean end after, or not); A ends and B takes
  control and raises CH1 to 30 V; B asks for a Safe State; B switches CH1 off; with the OFF obeyed or ignored.
  The points are where the instrument and the record are reached and where the job's result is made, so the
  matrix stays as the engine changes inside. The rules checked once it has settled: told or off (an ON its
  program was told of stays on at a clean end, one it was not told of goes off at any end, an abnormal end, a
  Safe State or B's OFF switch it off, and an ignored OFF stays owed and on record); an end returns once what it
  switched off has gone out, saying what was not confirmed; nothing but an OFF reaches an output owed OFF; a
  program that has ended and answers for nothing is forgotten. Targeted tests cover a stale block's cleanup and a
  later ON (U10), programs whose output a person confirmed off (U6), and a restoration racing a clean end. At
  this step 14 cases fail (U3, U4, U5, U6, U10) and are marked expected to fail, strictly: steps 4 and 5 remove
  the marks as they fix them.
- Step 4 (one ledger, one rule, one place to forget): who answers for an output is an activation, one ON of
  it (`_Activation(gen, owner)`), and an owed OFF one demand (`_OffDemand(gen, demander)`); `responsible`,
  `needs_off` and `off_owed_to` are read from them, and only the engine's helpers change them (`_activate`,
  `_owe_off`, `_discharge_locked`). A `preserved()` block records the activation of each ON it made (and of the
  ON each explicit OFF in it was about), so a stale block's cleanup switches off that very ON and not a later one
  of its program (U10); an ON sent again to an output that already reads ON stays the ON it was. Admission and
  each write that is not an OFF are decided by one rule (`_gate_locked`; at the write `_may_send`), so a change
  admitted before an OFF was owed (an ended program's cleanup) is refused at its write (U5). Ended programs are
  forgotten in one place (`_reap_sessions_locked`, at every record), once they answer for nothing and no job of
  theirs runs; the programs from before a restart with them, which opens what that blocked (U6).
- Step 5 (an end decided where the jobs run, and an ON told in one step): `_submit_end` is only the end's fence
  on the caller's thread (the session is "ending": nothing more of it is admitted, sent or told; its control, its
  open block and a restoration it no longer waits for end there); what it leaves on is decided on the executor
  (`_run_end`), after the job running now has settled, and switched off there, so the end's future completes once
  its OFFs have gone out, saying what was not confirmed (U9). A change ends in `_commit`: on record, then, under
  the lock, an ON it switched on is the job's outcome only if its caller still waits, its time has not run out,
  its program is open and in control and nothing changed since it was decided; otherwise its program is not told
  and the ON is untold (`_settle`), so it goes off at any end (U3, U4). A restoration that switched something back
  on commits by the same rule. `_wait` gives a caller that stops waiting the outcome decided before it did, as
  `override`, `begin_preserve` and `finish_preserve` already did. `_after_job` and its follow-up cleanup are gone.
  Every case of the interleaving matrix passes without marks. A consequence: while a program's end is being
  settled, another program is refused control as long as the ending one answers for an output that may be on.
- Step 6 (the ninth review's probes again): its scripts and desktop probes, replayed on the result (the ones that
  patched `_after_job` or read the panel's old fields adapted to `_settle` and `EngineTracker`), show every
  finding fixed: an ON refused at 0.0006 A after 0.0004 A was read, for a supply and a load (U1); a refused load ON
  showing CR at 100 ohm, after which a click switches it on in CR (U2); a clean end after a timeout leaving CH1 off
  with nothing on record, and a caller that stops waiting just after its ON was decided told it is on, which a
  clean end leaves (U3); an end at the moment a job's result is made, and after its restoration, agreeing with
  what was told (U4); B's 30 V never reaching CH1 while its OFF is owed (U5); five ended programs forgotten once
  CH3 was confirmed off (U6); a restarted service's ON shown, and no OFF claimed while a look settles a conflict
  (U7, U8); an end not done while its OFF is held, then saying CH1 is not confirmed off (U9); and a stale block's
  cleanup leaving a later ON of its program on (U10). Scripts that pass `expect_volts`, `expect_amps` or
  `expect_level` must pass what the instrument reported (`result.output.v_set`), not the value they asked for.

## Tenth review (Astra, 2026-12-21, on ae28f8f): NO-GO; round 11: every ON is acknowledged

Nine findings (V1-V9), two critical. What they share: "told" was recorded as its absence and per output (whatever
forgot to add to it, or removed too much, left an output on), and presumed where the engine is, not where the program
is; who an owed OFF binds was read from a string that a program's name could imitate; an OFF could be owed with
nobody left to send it again; an outcome that existed was not given to everybody entitled to it; and some race tests
never injected their race. The user decided that every ON is acknowledged by its program (V6), a contract change
(`protected_outputs/5`). Neon checked the plan before it was implemented, agreed with it, and added six sequences it
would have missed; planning it also found one of its own (W1). Steps, each committed green:

- Step 1 (who an owed OFF binds, and who answers for it): `_OffDemand(gen, exempt)`: `exempt` is the one program
  whose own OFF it is, None binds everybody (a Safe State, an override, an end, a restart, or two programs that both
  asked). No names, no prefix test: a program called `<script>` no longer slips past an Override's OFF (V8). An OFF
  demanded by a program of an output nobody answers for (left on by a program that closed, or switched on at the
  instrument) makes that program answer for it until it is confirmed, in `_owe_off` itself, so also for a
  restoration's OFF and the OFF before a load's mode change; before, neither its block's cleanup nor its end sent
  it again (W1). An OFF job knows the block it was asked for in (`_Job.block`), also once that has ended: when an
  OFF that seemed done turns out not to have taken (`_answered_again`), the block is about the ON it is now (V5).
  Tests: `tests/outputs/test_owed_by_whom.py`.
- Step 2 (every ON is acknowledged; V1, V3, V6, S1; contract `protected_outputs/5`): the engine keeps, per session, the
  latest ON of each output its program acknowledged (`_Session.told`), and `_run_end` leaves an output on only if that
  is the very ON it is now. What a program never heard of, whatever the reason (its wait timed out, the answer was
  lost, a caller forgot), goes off at any end; nothing has to notice that it was not told. An answer names its ONs
  (`ApplyResult.on`, `PreserveReport.on`): decided in one lock step with whether the program may be told at all
  (`_commit`), also for an ON that found the output on already (S1) and for a restoration (V3), and none in an answer
  with errors. Whoever receives an answer on a program's behalf acknowledges it: `LocalBackend` in this process, and
  `OutputClient` with `out_told` on the connection the answer came on, while it still has it. If the acknowledgement
  does not arrive, the program gets its result and a warning in the log, its connection is closed, and the service
  switches the output off: the program's next request says so. If the service refuses it (the session ended first),
  the program gets that instead of a result. An output with an earlier ON still in doubt goes off at any end,
  acknowledged or not: somebody has to answer for the ON that may still arrive.
  The race matrix (`tests/outputs/test_interleavings.py`) was rebuilt (V7): three ways to an ON (sent, found on, a
  restoration), at six points of each, against every event that can come in between, with the OFF obeyed and ignored,
  and with the answer lost on its way. An event is injected from its own thread and joined, and a case whose event did
  not happen where it says fails. Whether an OFF had to go out is derived from the trace at the moment the event was
  admitted, not from what the engine says. Fifteen mutations of these rules were each noticed by a test
  (`tests/outputs/test_acknowledged.py`, `tests/service/test_acknowledged_on.py` and the matrix).
- Step 3 (one outcome, for everybody entitled to it; V2, V9, S2, S3, S5, S6): the engine remembers every end's future
  (`_ends`, bounded, but one still under way, or whose output is still not off, is never dropped). A session asked to end again, while its end is under
  way or once it is forgotten, gets that end's outcome instead of "nothing to switch off", and a stopping service
  waits for the ends already under way. The program's own side does the same (`OneEnd`: `OutputClient`,
  `LocalBackend`, `OutputDriver`): a second `close()` waits for the first and returns, or raises, what that did;
  `abort()` waits for nothing; a `with` block that closed itself ends with its own exception.
  A restoration decides its outcome in one place and one lock step (`_restored`), also when it had nothing to do, so
  an end at that very moment comes either before it (and the report says it was cut short) or after it (and what
  was told stays on). An ON that fails ends it there: what went on again is switched off once, and no success is
  considered after that. Whether everything could be restored is known before the first ON. Every OFF it sends on
  that way is in its report if it is not confirmed, failed or only a person's to confirm, and so is an output it
  leaves to a Safe State under way (`_off_where_still_mine`).
  Tests: `tests/outputs/test_one_outcome.py`, `tests/service/test_one_end.py`; sixteen mutations, each noticed.
- Step 4 (the panel; V4): a look for which there was not even a connection is a failed look (`_could_not_look`), for
  an ordinary request and for a Safe State from the queue: the panel used to try again at once, over and over. It
  now shows UNKNOWN and tries again at the next view published or the next click. What is shown is marked stale under
  the lock it is replaced under (`_mark_stale_locked`), everywhere.
- Step 5 (replay): the sixteen probes of the tenth review and Neon's sequences S1-S5 were run again on this round (four
  of them hooked `_settle` or `_result`, which are gone: they hook `_commit` now). Each finding is gone: V1 and V3
  (`commit10`, `after10`), V2 (`ends10`: a second end waits, then says "failed"), V4 (`test_open10`: one error, then
  quiet), V5 (`block10`: `[True, False]` in all three cases), V6 (`test_rig10`: off with and without
  `keep_outputs_on`), V8 (`demands10`, `test_barrier10`: 5 V, not 30 V, whatever the program is called), V9
  (`rollback10`: CH1 and CH2 both named); V7's test is the rebuilt matrix. S6 is a regression test.

What is accepted: a program whose acknowledgement could not be delivered is told that its output is on, with a warning
in the log, and finds its connection lost at the next request; the output goes off as after any lost connection. The
other way round it could have been told that an ON failed which `keep_outputs_on` then leaves on.

## Eleventh review (Astra, 2026-12-21, on 7e4b887): NO-GO; round 12: a fault model

Thirteen findings (X1-X13), four critical. The criticals share one double fault: an OFF is ignored, and one reply says
OFF while the output is still on. The engine took one reply as proof, dropped the obligation, and what came next (a
restoration, an override's successor, a program's end, the CLI's second request) went on from there. The user decided
three things: an OFF counts after two agreeing reads; an output that reads ON again within about 3 s of a confirmed OFF is
switched off again, even if a person pressed ON at the front panel; and which faults the engine has to survive is
written down (the fault model above), so that a review can be about that list. Steps, each committed green:

- Step 1 (an OFF that holds; X1, X2, X8, X10): `_read_state` needs two agreeing replies for OFF; `_came_back_locked`
  takes a confirmed OFF back when the output reads ON soon after, gives it back to the program that answered for it, and sends OFF
  again by itself (bounded); `_as_last_read` makes every multi-output OFF pass (an end, an override, a Safe State, a
  restoration, a stale block's cleanup, the recovery after a restart) say what the last read says. An OFF MetriDeck
  imposes binds the program whose own OFF was still owed as well. Tests: `tests/outputs/test_off_evidence.py`.
- Step 2 (X3, X6, X9): the CLI sends `--off` with its settings as one request, so no setting reaches an output whose
  OFF did not take, and `psu off` for every output judges by a last read. A driver connected again after a close can be closed again.
  What a `preserved()` block could not put back, or only a person can confirm, is logged and kept in `last_preserved`,
  and so is what a `with` block left open. Tests: `tests/outputs/test_said_and_ended.py`.
- Step 3 (X4, X5, X7, X11, X13): a wait on the engine's own thread, which could never end, is refused with
  `WaitsForItself` (an OFF, an end or a Safe State asked for there is done once the callback returns); a request id is
  remembered after its result is dropped (100,000 per session), so a late copy is refused instead of done again; only
  an ON that an answer offered can be acknowledged; each caller gets its own copy of an end's results. The
  acknowledgement may take up to a second more than the request had, which is now documented and tested. Tests:
  `tests/outputs/test_callers_and_ids.py`.
- Step 4 (X12, and the fault model as a test): the race matrix now has a writer that renews its control after each
  imposed OFF, one queued before it, and an override overlapping a program's own OFF; without the barrier 60 of its
  373 cases fail (before: none). The fault model and the random programs (see above) are new. On the engine of
  `7e4b887` the fault model finds the double fault of this review by itself. On this round's it found three more
  defects, which no review had reported:
  - after an OFF of a load that had not worked, a change of its mode by the same program (which switches the input off
    first, successfully this time) switched it on again, and a `preserved()` block restored such an output to ON;
  - a program that switched an output on again after its own failed OFF was told it is on, but its old OFF stayed owed, so a
    clean end switched it off;
  - a restoration that was cut short, or failed, did not name every output it had left off.
  Tests: `tests/outputs/test_last_word.py`.
- Step 5 (replay): the probes of the eleventh review and those of the tenth were run again on this round. X1 (`restore11`):
  30 V is set only while CH1 is off; X2 (`override11`, `test_wire11`): A's 30 V is refused; X3, X4 and X5 (`ends11`): the
  output goes off when a connected-again driver fails, nothing hangs, and both ends say "failed"; X6 (`cli11`): OFF, not ON at
  30 V, and the load stays off; X7 (`test_wire11`): the late copy is refused, CH1 stays off; X8 and X9 (`more11`): CH1 off,
  and the note about CH3 logged; X10 (`unreported11`, `test_delivery11`): both outputs off, as reported; X11: refused; X12: see step 4;
  X13: 0.665 s for a request of 0.4 s, as documented. The tenth review's findings stay fixed. 1,250,000 random programs
  passed.

What is accepted: the reply to an acknowledgement can be lost after the service has it. The program then finds its connection
closed although its ON counts as acknowledged, and with `keep_outputs_on` the output stays on. An end inside a
`preserved()` block switches off what was switched on in it, also after somebody else cut that block off. An ON told
while an earlier one is still in doubt goes off at any end.


## Twelfth review (Astra, 2026-12-22, on 8c54901): NO-GO; round 13: one wrong reply of any kind

Ten findings (Y1-Y10). Six were defects (Y1, Y5-Y9), one of them (Y1) made by round 12, and Y10 a gap in the tests. Two
(Y2, Y3) needed a reply that is wrong and looks right, which the fault model of round 12 allowed only for a false "OFF";
the user decided that one such reply, whatever it says, has to be survived. Y4 is not a defect: a late copy of a request
carries the authorization and the deadline of that request, and is refused for them; the probe sent it with a new
authorization, which only the program itself can do. Steps, each committed green:

- Step 1 (Y1, Y7): an ON that takes back an OFF that had not worked is an ON of its own, which its program has to
  acknowledge. What a `preserved()` block switched on goes off with it also where the output was on before the block and
  was switched off in between. Tests: `tests/outputs/test_last_word.py`.
- Step 2 (Y5, Y6, Y8, Y9): every OFF is on record before it goes out; an OFF or a Safe State whose id another request
  used goes out; waiting for the engine on its own thread raises `WaitsForItself` everywhere; an output that keeps coming
  back on is switched off again by itself three times in 30 s, whatever asks for it. Tests: `test_records_and_ends.py`,
  `test_callers_and_ids.py`, `test_off_evidence.py`.
- Step 3 (Y2, Y3): what an ON or a finished OFF depends on is asked until two replies agree. Tests:
  `test_agreeing_replies.py`.
- Step 4 (Y10): the fault model accepted what it should have caught, as its oracle followed the engine's own account where
  that was convenient. It keeps an account of its own now (`tests/outputs/world.py`). It notices by itself every defect of
  this review that lies in the model, and the three broken engines that the review had shown to pass. It has also found
  five defects that no review had reported:
  - a load that came back on after its OFF was switched on again by its program's next change of mode;
  - that an output had come back on after its OFF was on record only when the job that saw it was done, so a service that
    died before that did not know;
  - an output that another program had switched off, and that came back on by itself inside a `preserved()` block, was
    left on when that block was cut off;
  - what a setting was before it is written was asked once. If that one reply was wrong, a write that was not needed went
    out, its readback was as asked whether it had arrived or not, and arriving late it undid the next change, on an
    output that was on;
  - an output came back on after its OFF, one reply said so, and the next was lost: that one reply was forgotten, and the
    next setting reached the live output. The same after an ON that was cut short right after its last look had found the
    output on.
  - and one that this round had made: a change of a load's mode made an input that another program had left on count as
    on since before a `preserved()` block, so an ON asked for in that block stayed on after it.

  Tests: `test_off_evidence.py`, `test_last_word.py`, `test_agreeing_replies.py`.
- Step 5 (a command that arrives late because of this computer; no review had reported it, found while preparing the
  bench test): a TCP connection that was given up was closed politely, so the system went on sending what had not
  arrived. With a network that was really taken away, the ON arrived 5.6 s after it had been given up. A failed
  connection throws it away now, and only an orderly `close()` still delivers the last command. No simulator shows this.
  Tests: `tests/drivers/test_transports.py`.
- Step 6 (found by the rehearsal of the bench test): a setting that was there already was not in the answer, so a script
  that passed the answer's settings on with its ON had that ON checked against nothing. The oracle judges the settings
  in every answer now. Tests: `test_agreeing_replies.py`.
- Step 7 (found by a random program): an OFF from the start of a `preserved()` block's end can be carried out late, while
  the next output is switched back on. The last replies then said OFF, and the report still named that output as on. It
  counts as a restoration that is not complete now. Tests: `test_last_word.py`.
- Step 8 (docs, and the probes of the tenth, eleventh and twelfth review again): the ones that used names of the old
  oracle or of the engine's insides were adapted, and each one was followed to the point it is about. Twelfth review:
  what a block switched on goes off with it, cut off by another program, by a Safe State or finished (`stale_block`:
  `[True, False, True, False]`); a service that dies right after an OFF switches off after its restart (`restart`); an
  output that keeps coming back on is switched off again three times in all, not three times per request (`reoff`); a
  false reply no longer passes for an ON, a setting or a restoration (`stale`, `live`: refused, and what may still go on
  stays owed); the broken engine that the old oracle passed is reported (`oracle`). The findings of the tenth and
  eleventh review stay fixed. One probe of the tenth had never reached its point (`after10`, the program's end during a
  restoration); the end was tried at 26 moments of it instead: CH1 is off each time, and no program was told that it is
  on.

What the model notices was tried with 28 mutations of the engine (as of step 4), against `test_fault_model.py` and the
random programs alone. They notice all of them: the defects of this review (Y1, Y2, Y3, Y5, Y7), its three broken
engines (no automatic re-OFF, an acknowledgement not compared at the end, an earlier ON in doubt ignored there), each of
the defects above, a Safe State, an ON or a setting that is not on record first, an OFF that does not wait until an
earlier ON can no longer land, and a single reply taken where two have to agree (at each place by itself). On the engine
as of step 7, 1,500,000 random programs with seeds of their own pass.

What is accepted: an output that comes back on after its OFF is only noticed if its state is read within 3 s, and not by
a service that was started again in between (K23). An output whose OFF was never confirmed, and that is seen ON later,
is not switched off again by itself: it stays owed, visible, and blocks what K22 and the rules above say it blocks.
(Round 13 also left an OFF that could not be delivered to be asked for again. Round 14 changed that.)

## Thirteenth review (Astra, 2026-12-22, on 787bd38): NO-GO; round 14: the bench test, and what the model let pass

Seventeen findings (Z1-Z17), all of them reproduced. The user decided: fix what is unsafe, or stands in the way of a test
on a real instrument (Z1-Z7, Z9-Z11, Z14, Z16); write down the rest (Z8, Z12, Z13, Z15, Z17: K26-K30); and send an OFF
that could not be delivered by itself, which round 13 had left to be asked for again (K24). Steps, each committed green:

- Step 1 (Z3, Z4, Z6): within 3 s of an OFF a look asks twice, also where the first reply only says what was known; one
  reply that says ON is on record before anything else is asked; and a new connection asks who is there until two
  replies agree, also when the first names the right unit. Tests: `test_hold_and_identity.py`.
- Step 2 (K24): an OFF that never reached the instrument goes out by itself. Tests: `test_undelivered_off.py`.
- Step 3 (Z1, Z2, Z5, Z11, Z14, Z16): the guided bench test (`tools/bench_outputs.py`) switches something on only after
  it has seen everything off, takes nothing but a clear yes from the person, and says at its end whether the last Safe
  State worked. Tests: `tests/bench_tool/`.
- Step 4 (Z7): the plan said that a disk that hangs does not hold an OFF up. That was true of the OFF's own record, not of
  the writes before it: with 2 s for each write, a Safe State waited 7.5 s. The record has a thread of its own now.
  Tests: `test_slow_disk.py`.
- Step 5 (Z10): a copy of a request that came after its id had been forgotten was done again. Round 13 had called that
  impossible (Y4), as a copy carries its old deadline and authorization; but a program chooses its deadline, and an
  authorization lasts for as long as nothing is switched off. Tests: `test_callers_and_ids.py`,
  `tests/service/test_timing_and_order.py`.
- Step 6 (Z9): two broken engines of the review passed the whole model: one that answers "off" to an ON that worked, and
  one whose Safe State switches CH3 on. The oracle now checks every state in every answer and view against what the
  instrument said and whether it was true, has CH3 in its scenarios and random programs, counts a single true "ON" after
  an OFF, and gives every late command its own time. A person who looks is part of it too, and random programs run on an
  instrument whose first OFF does not hold as well.

  Three flaws of the test world came to light with that: an instrument that ignores OFF, and a second fault at the same
  command, left a fault armed for the next one, or carried that OFF out after all.

What the random programs found in this round, all of it fixed:

- The OFF for the end of a program counted as delivered where an earlier OFF of that output had arrived and not worked,
  so it did not go out by itself. (1 in 200,000 programs before step 6, 1 in 20,000 with the stricter model.)
- An end, an override or a Safe State said that an output was confirmed off when one reply had shown it on again and the
  replies after that were lost. Its OFF was owed again by then, and went out; only the answer was wrong.
  (3 in 1,000,000, with the stricter model. Test: `test_off_evidence.py`.)
- An output came on again after its OFF, and before anybody saw that a program asked for OFF itself, without getting an
  answer. That OFF, which binds only the others, stood for both: the program could set a voltage while the output was
  on. (1 in 1,000,000, with the stricter model. Test: `test_owed_by_whom.py`.)
- The report of a `preserved()` block that could not restore everything did not name an output that was still on by then
  and about to go off: it had come on again after its OFF. (1 in 1,000,000. Test: `test_last_word.py`.)
- A block counted a load's input as its own that another program had since switched on and left on on purpose, if the
  block's program then changed the mode: it went off with the block. This took two corrections, as the change of mode may
  also find the input on again by itself. (1 in 1,000,000 each. Test: `test_last_word.py`.)

The other reports, 3 before step 6 and 15 with the stricter model, were mistakes of the oracle, which are corrected. It
had judged an answer by what the engine did after it, and let the engine's own later look count as the program's; it
forgot that a program was told of CH3 when a late OFF reached that; held against the service what one had seen that died
before it could write it down or ask again; and did not know that an OFF in a `preserved()` block outlasts a change of mode, or that
an ON can arrive late although the output was seen on before that, for another reason.

What the model notices was tried again with twelve mutations of the engine: the two of the review; one ON that is not
enough, and one wrong OFF that is; a late ON to CH3 that is not waited for; an arrival that is assumed; a person's word
that is always taken; CH3 left on after a block; an output that is unknown and shown as it was; and the gap above. It
notices ten. The other two do no harm that it could see: one only sends an OFF again, and one changes what is shown while
an OFF is under way.

## The bench test looked at again (Astra, 2026-12-22, on a85daca): NO-GO for tests with something on

Only `tools/bench_outputs.py` was looked at. It was fit for `--only look`, and not for anything that switches. Eleven
findings (R1-R11), all of them reproduced on the simulator, but for one claim about how the Owon starts, for which there
was no manual at hand. What each step of the script checked had been mended case by case in round 14; now the rules are in
one place each, and every step goes through them:

- **Everything off comes first (R4, R5).** At the end the Safe State is asked for before anything is shown, asked or
  saved. A second Ctrl-C, or a window that shows nothing any more, had left an output on. The first Ctrl-C ends the test
  and no further one gets in between. A try that failed is a result, as is a service that did not start. What is still
  seen on then is tried once more after the person has helped, and each output is asked about by itself.
- **One way to switch on (R2, R10).** Right before each ON the supply's status word has to say "independent" and "no
  timer" (in series an output has twice the voltage, and a timer changes the settings by itself), and what the
  instrument says it is set to has to be at most 5 V and 0.5 A. A person's yes does not outweigh that, and is asked for
  as well: at the start, and after the cable was out. The step for the supply's own modes checks that the word tells
  them apart, as everything else relies on it.
- **A clear yes, or it ends (R1, R3).** That holds for the display too, for "is it on", and for the reading of the
  multimeter: no reading is not a pass. After any other result that is not as expected the person decides whether the
  test goes on.
- **The person knows beforehand (R6, R11).** Wiring, the multimeter's sockets, and a source on a load are asked about
  before anything is sent, one at a time. Before the service is killed or the cable is pulled somebody has to be at the
  OFF key. CH3 gives up to 3.2 A, which nothing limits: its step runs only if it is named.
- **Proof (R7, R8, R9).** Only `SafeStateLatched` counts as refused by a Safe State; a change of mode has to lie between
  a confirmed OFF and the ON; what the person saw at the front panel has to agree with what was reported; and each step
  is checked by itself for having switched on nothing but its own output.

Found on the way: closing the window would have ended the service together with the script, and with something on nobody
would have switched it off. The service has a console of its own now.

Thirty-six rules of the script were taken out one at a time; the tests in `tests/bench_tool/` notice each of them. The
script has still not been run on a real instrument.

## The bench test looked at once more (Neon, 2026-12-22, on 67fc581): NO-GO for tests with something on

Neon had not seen the script before. It found the rules of the last section sound, and nine ways around them (S1-S9), all
of them there in the code. R3, R4, R6 and R9 are closed; the others were closed in part, and the rest of them is here:

- **The service is replaced if it does not answer (S1).** Everything off at the end had only started a new service where
  the old one had ended. One that was still starting, or hung, was asked twice in vain, and an output stayed on. The
  person hears of a try that takes longer than 10 s, and is told to switch off by hand meanwhile.
- **The test script goes with the test (S2).** With its own console (see above) the helper of the step `killed` outlived a
  closed window and kept its output on for up to 10 minutes. It ends now when the other end of its input is closed.
- **Every ON (S3, S6).** Three had gone past the one check: what a `preserved()` block restores, the ON in the desktop
  app, and the one a Safe State should refuse. One wrong reply could decide that the outputs are independent; it takes two
  in a row that agree. At `--amps 0.01` the change of mode of a load drew more than was chosen.
- **One question at a time (S4, S9).** "Is it in series mode, and is everything still off?" had one "no" for two answers,
  and with an output on the test went on. The questions about a load's source were three in one. A load is not measured
  with a multimeter, and is not asked about one. Fewer questions in all: after an ordinary OFF that MetriDeck sent and saw
  arrive, only the first time; wherever an OFF should come by itself, and in the end, always.
- **The press right after an OFF (S5).** Pressed later than 3 s it passed, though nothing had been shown; and the test's
  own OFF could come so soon after the press that it was taken for the automatic one.
- **What was sent (S7).** A write that failed counted as an OFF that had gone out. It does not now; an ON that failed
  counts, as it may have arrived.
- **What it says in the end (S8).** Nothing to do is not a success (exit code 2), and only looking is checked for having
  sent nothing also after a step that switches.

Not known until there is an instrument: whether the SDL and the Owon lock their keys again while they are asked all the
time; whether a timer of the SPD that is paused keeps its bit; and whether the SDL takes 0.1 W in constant power.

Neon's recheck (on 7a21d11): GO for all of it, with four small gaps (T1-T4), closed since. A connection is dropped, not
closed, where a step goes wrong: a service that hangs had been waited for up to four times 40 s, and what its end raised
could take the place of a Ctrl-C, after which no further one was heard. Switching off after a step that went wrong is the same as
at the end. After the key for independent mode the person is asked again whether everything is off, as CH3 cannot say so.

Seventy-two rules of the script were taken out one at a time, and the tests notice each of them. It has still not been run
on a real instrument.
