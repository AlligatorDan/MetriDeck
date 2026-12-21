# Output safety design review

**Verdict — proceed with the architectural rework, with changes to the draft.** I would block the current implementation and also block implementing A–H exactly as written. The central idea is sound. The remaining problems concern the boundaries of the engine, the meaning of confirmation, and the conditions under which a new authority may take over.

I reviewed the working-tree implementation, the third review, its four reproduction files, and the existing safety tests. I also explored several small state models using Python 3.10.11 in an isolated temporary directory. I made no repository changes, contacted no instruments, and did not rerun the repository test suite.

## 1. What I would build from a blank sheet

I would give each physical supply or load **one authoritative executor in the local service**, with exclusive responsibility for its instrument connection, operations, evidence and cleanup.

Every desktop, Python and CLI operation goes through that executor. Each operation expresses an intention such as changing voltage, enabling an output, or restoring settings. The executor decides the required instrument exchanges.

There are four distinct concepts.

| Concept | What it establishes |
|---|---|
| Control | Which session may make ordinary changes |
| Authorization | Whether this particular decision is still valid |
| Evidence | What the instrument has actually reported |
| Responsibility | Whose abnormal termination requires cleanup |

These concepts have different lifetimes. An OFF can revoke authorization without discharging responsibility for another channel. An instrument can confirm ON without establishing who caused it. A connection can disappear without proving that anything went off.

I would also make the executor the only component that can construct a confirmed result.

### Comparison with the draft

| Draft | Assessment |
|---|---|
| A. One engine | Correct, but one engine **per physical instrument**, not per driver or access path. |
| B. Whole operations | Correct. Remove unrestricted raw command access for protected instruments. |
| C. Epoch | Necessary but insufficient. Add an admission barrier, immutable operation authorization and explicit transaction cancellation. |
| D. Proof | Correct for outstanding replies. Incomplete for outstanding commands whose execution is uncertain. |
| E. Responsibility | Correct diagnosis. I would simplify the permitted handoffs enough to need one active responsible session per output. |
| F. `preserved()` | Correct direction. Require a verification barrier across the entire restoration before the first automatic ON. |
| G. Desktop | Correct direction. The service must participate in closing, and the desktop must retain enough information to handle service loss. |
| H. Fewer features | Strongly agree. Cut further, especially unrestricted raw access and real direct connections. |

Your diagnosis is substantially right. One qualification matters. The problem is not simply the number of guards. A correct system still needs several pieces of state. The problem is that the current guards represent overlapping, independently maintained versions of the same facts.

For example, the driver records an attempted ON in [scpi_profile.py:1033–1051](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/scpi_profile.py:1033), the service assigns responsibility separately in [slots.py:334–341](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/slots.py:334), and emergency completion edits both authorization and the driver's record through separate paths. There is no single event at which all three agree.

### Cheaper alternatives

**Targeted fixes.** Suitable for N14, N16–N19 and some transport defects. Insufficient for N1–N3, N8–N10 and N13. Correcting those within the existing architecture would introduce something very close to a distributed transaction protocol between two independently switching implementations.

**Cut much further.** Require exclusive access, prohibit all live changes, remove restoration and permit only verified cold configuration followed by explicit ON. This is technically attractive, but sacrifices useful functionality that the user has already selected. Direct-only operation would also lose crash protection.

**My recommendation is the service-owned engine with a deliberately smaller protected API.** Keep the existing service infrastructure and instrument-specific knowledge. Replace the switching architecture.

## 2. Findings N1–N19

The assessments below concern the draft as supplied, before my additional recommendations. “Moves” means the proposed structure provides a place to solve the problem, but the specified rules still permit the underlying failure.

| Finding | Draft | Required change |
|---|---|---|
| N1 — Same-driver emergency overtaken by ON | **Moves** | Serialize actual transport access and account for a write already past its authorization check. Never reinstate an earlier decision through an emergency caller exemption. [Driver:1033](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/scpi_profile.py:1033), [slot:393](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/slots.py:393) |
| N2 — Release or queued first ON survives Safe State | **Moves** | Eliminate release/reacquire and prohibit obtaining a fresh token for an old queued decision. A driver that has never controlled anything must also be fenced. [Driver:750](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/scpi_profile.py:750), [slot:274](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/slots.py:274) |
| N3 — Ordinary Safe State interleaved between channels | **Removes** | One uninterrupted service transaction through the final result, with no alternative ordinary implementation. [Driver:1256](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/scpi_profile.py:1256) |
| N4 — Stale TCP confirmation | **Moves** | D covers interruption, but B still relies on recognizing raw commands, and TCP can reconnect internally. Enforce conversation integrity below all query paths. [Transport:337](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/transport.py:337), [transport:371](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/transport.py:371) |
| N5 — Window closes during implicit load ON | **Moves** | Closing must fence admission before inspecting state and reconcile every outstanding operation. Invalidate the displayed state on every potentially energising Apply. [Panel:1045](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/desk/scpi_panel.py:1045) |
| N6 — Unsafe restoration or incorrect settings | **Removes**, with qualification | Require confirmed OFF even for an output that was never switched during the block. Verify all participating channels before any automatic ON. [Driver:1454](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/scpi_profile.py:1454) |
| N7 — Direct-to-service migration loses cleanup | **Moves** | H must become an actual prohibition. Removing real direct operation is simpler. [Driver:730](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/scpi_profile.py:730) |
| N8 — Failed ON erases former responsibility | **Moves** | E retains prior names during uncertainty, but an ON readback cannot establish that the newer command caused ON. Require a safe handoff. [Slot:338](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/slots.py:338) |
| N9 — Old cleanup or restoration affects newer owner | **Moves** | Protect the first restoration OFF as well as subsequent ON. Cleanup must be conditional on current responsibility and service incarnation. [Driver:1411](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/scpi_profile.py:1411), [driver:1530](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/scpi_profile.py:1530) |
| N10 — Failed retirement forgotten | **Moves** | Specify where unresolved state survives, which operations it blocks, and who retries it. A warning alone is insufficient. [Slot:540](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/slots.py:540), [server:554](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/server.py:554) |
| N11 — Override targets wrong program | **Leaves** | Display both roles and submit an expected session, role and generation. Reject a changed target atomically. [Status:78](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/desk/status.py:78), [server:1060](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/server.py:1060) |
| N12 — ON through `query()` | **Removes exact reproduction** | Refusing mismatched command forms fixes the reproduction. Arbitrary alternative spellings, compound commands and state-changing queries remain a broader bypass. [Slot:357](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/slots.py:357) |
| N13 — Reader disconnect triggers another operation's cleanup | **Removes** | In-progress OFF belongs to its transaction. Disconnect cleanup selects only obligations belonging to the ending session. [Server:700](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/server.py:700), [slot:399](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/slots.py:399) |
| N14 — Untouched Apply overwrites settings | **Removes**, with qualification | Send only edited fields. A level-only edit must carry its expected load mode. [Panel:975](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/desk/scpi_panel.py:975), [panel:1057](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/desk/scpi_panel.py:1057) |
| N15 — Earlier CH3 shutdown escapes acknowledgement | **Removes** | Preserve unconfirmed results independently of who initiated shutdown. Acknowledge a specific result revision. [Window:1145](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/desk/window.py:1145) |
| N16 — Incomplete service result accepted | **Leaves** | Enforce a complete, typed channel inventory in the shared client decoder before updating any view. [Driver:686](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/scpi_profile.py:686), [panel:701](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/desk/scpi_panel.py:701) |
| N17 — CLI reports successful contradictory OFF | **Leaves** | Return the final verified state from the operation. Any later included contradictory reading makes the command unsuccessful. [CLI:298](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/cli_scpi.py:298), [CLI:402](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/cli_scpi.py:402) |
| N18 — Default limits disappear | **Leaves** | Compile effective limits per bound once, shared between enforcement and presentation. [Driver:904](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/scpi_profile.py:904), [panel:366](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/desk/scpi_panel.py:366) |
| N19 — Reconnect skips identity | **Removes**, with qualification | The engine must own every physical reopen, including transport-level automatic reconnects. Clear old identity before attempting one. [Driver:747](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/scpi_profile.py:747), [loader:49](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/loader.py:49) |

N20–N24 remain outside this implementation, as requested.

## 3. Where the epoch falls short

### 3.1 Authorization must travel with the decision

The following sequence defeats an epoch implementation that obtains its token lazily.

1. The person clicks ON while the panel is waiting to open.
2. Another client completes Safe State.
3. The original worker finally opens the instrument.
4. The worker receives the current epoch and executes its earlier click.

The server sees an apparently fresh request.

This is particularly relevant to [the panel's queued closures](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/desk/scpi_panel.py:743) and [automatic control recovery](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/desk/scpi_panel.py:624).

**Rule:** A sensitive decision without an already established authorization cannot be queued for later execution. Connect and obtain status first, then require a fresh decision. The Python driver captures its existing authorization at public method entry, before waiting on a local lock. A GUI click captures the authorization associated with the displayed state.

An old request must never be automatically resubmitted with a new authorization, including following a reconnect, control change, service restart or transient failure.

For a new CLI invocation, define the supported decision boundary as a freshly bound command session. The service cannot establish when somebody typed a command into a shell or when an external scheduler decided to launch it.

### 3.2 Authorization checking and writing are different events

Consider this sequence.

1. ON passes its epoch check.
2. Safe State invalidates the epoch.
3. The original ON is transmitted.
4. Safe State performs its OFF and verification.

This can be acceptable if the ON is accounted for as already in progress, the OFF follows it in guaranteed instrument execution order, and no stale continuation follows.

It is unacceptable for Safe State to complete while the authorized write is still capable of taking effect later.

The crucial point is an atomic **reservation of the next physical action** under the engine's state lock. At that point it records the action as potentially effective and records responsibility. The operation then retains exclusive use of the physical conversation until it finishes or reaches a defined cancellation boundary.

There will always be a gap between releasing a software lock and transmitting bytes. The design must account for that gap.

### 3.3 A fresh reply can still be insufficient

This is the largest missing part of D.

- An ON leaves a TCP connection.
- Communication fails before its disposition is known.
- A new connection opens and identifies the same instrument.
- OFF is sent and a fresh status reply says OFF.
- The instrument processes the old ON afterward.

A fresh reply establishes state at the observation. It does not establish that an earlier connection has no delayed work.

The same distinction applies to buffered serial commands, USB/VISA operations and firmware command queues.

The engine needs two independent uncertainty conditions.

- **Reply uncertainty** means the next answer might belong to an earlier request.
- **Execution uncertainty** means a previously transmitted change might still take effect.

A proven synchronization or completion mechanism may clear them, depending on the instrument. Reopening and checking identity alone cannot universally do so.

Continue attempting OFF when possible. If an earlier energising write cannot be excluded from subsequent execution, report failure and retain the unresolved condition. Never retry an uncertain ON automatically.

### 3.4 Safe State completion and receipt are different events

I exhaustively enumerated the 126 order-preserving interleavings of a four-event ON and five-event Safe State in a small abstract model.

The ON consisted of decision, authorization, transmission and physical application. Safe State consisted of admission barrier, OFF, observation, service completion and client receipt.

The model produced these results.

| Policy | Counterexamples with an older decision taking effect after service completion |
|---|---:|
| Check epoch only | 11 |
| Serialize through transmission | 4 |
| Serialize through physical application, obtain token at admission | 16 |
| Capture at decision, serialize through physical application | 0 |

Even the last policy admitted three schedules where a decision made after service completion but before client receipt took effect after receipt.

A representative sequence is service completion, new decision, new authorization, client receipt, new ON transmission.

Keeping authorization closed through receipt removed those schedules in this model. These are counts in a deliberately small abstract model, not measurements of repository behavior or proof of the complete design.

**I recommend a latched Safe State.** Completion invalidates every prior authorization. A fresh authorization requires an explicit subsequent action against the completed stop revision. A person must see the new state before re-enabling. An existing script must explicitly reopen or perform a documented re-arm after observing the result.

For the strongest interpretation of I1, require an acknowledgement of the delivered result before issuing a new authorization. Lost acknowledgements leave the instrument inhibited until explicit recovery. Do not silently unlock after a timeout.

### 3.5 Internal OFF and explicit OFF need different semantics

A load's temporary OFF during a mode change is an internal step of one admitted operation. It cannot issue a general new authorization. Its later ON remains dependent on the original operation's validity, confirmed initial ON, successful OFF and verified settings.

A separate public OFF, including one issued through the same driver, is a new shutdown intention. It invalidates earlier automatic re-enablement.

I would therefore change the current behavior expected by [test_a_drivers_own_off_does_not_stop_its_next_step](C:/Users/Patri/OneDrive/Documents/MetriDeck/tests/service/test_output_safety.py:358). An explicit OFF inside `preserved()` should inhibit automatic ON at block exit. An internal temporary OFF should not.

A program's own Safe State must also invalidate its snapshot. Distinguishing callers by PID or a special `own` connection exemption is unnecessary and unsafe.

### 3.6 Two overlapping Safe States

An odd/even epoch convention and a single `stopping` boolean both fail if two stops overlap.

I enumerated the 30 valid interleavings of two stop starts, two corresponding finishes and an ON admission. Each of those approaches admitted four invalid schedules. A count of outstanding stops admitted none.

Use a pending-stop count, or one active stop transaction with a properly defined set of joined callers. Do not allow the first completion to reopen admission while another stop remains outstanding.

### 3.7 A confirmed ON does not prove responsibility transfer

Suppose A switched CH1 on. B subsequently tries to switch it on and the instrument ignores B's command. A state query still returns ON.

The old and new histories are indistinguishable from the reply.

I tested this distinction in a small ownership model. Replacing the owner on transmission lost protection following both an unanswered and a positively answered ignored command. Replacing it on positive readback still lost protection in the latter case.

The simplest solution is prohibiting that transition. A new program cannot acquire responsibility for an output still subject to another program's cleanup obligation merely by sending ON.

### 3.8 Multiple drivers, direct links and service restarts

Two driver objects in one Python process are separate sessions unless the application deliberately shares a single driver. PID and process name are diagnostic information. They confer no authority.

A second direct driver or direct program beside the service makes all service epochs ineffective. This includes the current address override in [open_instrument:65–72](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/__init__.py:65) and [cli_scpi:128–134](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/cli_scpi.py:128).

A replacement service must have a fresh unpredictable incarnation ID. The current `(pid, port)` exposed in [client.py:604–607](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/client.py:604) is insufficient. A replacement slot within the same service also needs a distinct incarnation.

An old client's cleanup against a replacement service must always be refused. Recovery belongs to the service's retained obligations.

## 4. Decisions on the seven open choices

| Choice | Decision | Reason |
|---|---|---|
| a. Epoch granularity | **Per instrument** | The link, control, mode, profile, identity, Safe State and restoration are instrument-wide. Keep per-output evidence revisions separately. |
| b. Every other connection loses permission at any OFF | **Invalidate outstanding sensitive decisions globally. Revoke the affected writer. Keep readers connected.** | A passive reader has no standing write permission to revoke. It must obtain fresh authorization before becoming a writer. |
| c. Responsibility | **One active responsible session per output, with a separate persistent cleanup obligation.** | Prohibit ambiguous handoffs. A list of possible owners is necessary only if those handoffs remain supported. |
| d. Direct connection | **Require a service for real supplies and loads.** | A direct engine dies with the client, cannot coordinate with other clients and cannot clean up after process termination. |
| e. Compatibility | **Refuse incompatible protected operations in both directions.** | An older client cannot supply decision-time authorization. An older service cannot enforce it. |
| f. H features | **Drop public release, live session reconnect and mid-session migration. Make `emergency_off()` an alias.** | Each independent path creates a separate way to regain authority or lose responsibility. |
| g. Control | **One writing session per instrument, multiple readers, anyone may explicitly request OFF or Safe State.** | This keeps the supported state space understandable and allows independent monitoring. |

### Ordinary channel sharing

The user has not confirmed exclusive control. I recommend asking them to accept it.

If A is running CH2 and B switches CH1 off, CH2 should remain physically unchanged. A's already-decided changes are invalidated and A is told why its run was interrupted. A retains its crash obligation for CH2.

B does not automatically acquire permission to modify CH2.

For a first release, I would refuse a new writer while a different live session has outstanding responsibility, unless the disputed outputs have been confirmed off or the previous session has explicitly ended cleanly. Disjoint-channel concurrent automation can be added later if the user genuinely needs it.

The desktop can relinquish idle control through a clean session end when it owns no outputs and has no snapshot. It need not retain indefinite control merely because a panel is visible.

### Compatibility details

Keep protocol 2 for existing unrelated instruments. Negotiate a distinct, versioned protected-output capability in [server.py:865–921](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/server.py:865).

For protected slots:

- Require the client and service to understand the new operations and result schema.
- Validate model, normalized endpoint, profile version or digest, and channel inventory.
- Reject unsupported clients before they can send raw changes or obtain a lifetime hold.
- Never fall back to direct access following service incompatibility, mismatch or discovery failure.
- Preserve a narrowly defined, version-compatible emergency request only if it genuinely meets the complete Safe State contract. Otherwise report that shutdown could not be established.

Reuse [ensure_service](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/launch.py:215). Support address-based commands through a service-managed temporary registration or require registration initially.

The existing single-instance mechanism in [app.py:237–264](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/app.py:237) is scoped to a service directory. Different directories, aliases, different user accounts and different machines require explicit consideration. For cooperating local services, reserve normalized physical endpoints independently of the configured instrument ID.

## 5. Smallest engine I would implement

### State

One engine per instrument, with three small records.

| Record | Fields |
|---|---|
| Instrument | Physical binding, immutable compiled profile, service and slot incarnation, authorization epoch, observation revision, controller session, admission state, pending stops, active operation, link generation and uncertainty |
| Session | Unique ID, lifecycle, explicit cleanup opt-out, current authorization, optional active snapshot |
| Output | Current reported state, last valid evidence, last attempted command, responsible session, outstanding shutdown obligation and its revision |

Evidence includes the channel, observation sequence, link generation, time and decoded reply. Keep the original reply for diagnostics where practical.

An operation record includes its ID, originating session, immutable authorization, affected channels and whether a physical action has been reserved or attempted.

A snapshot is held by the engine and referenced through an opaque handle. It contains the binding, authorization, original readings, required settings and affected outputs.

Do not persist live socket objects or active session permissions. Persist unresolved physical obligations.

### Output transitions

| Event | State | Responsibility and obligation |
|---|---|---|
| Initial connection or replacement | UNKNOWN | Retain outstanding obligations |
| Valid state query | ON or OFF | Discharge an applicable obligation only when the evidence is sufficient |
| ON reserved for transmission | UNKNOWN | Record responsible session before transmission |
| ON status confirmed | ON | Retain responsibility |
| ON outcome uncertain | UNKNOWN | Retain responsibility and inhibit unsafe continuation |
| OFF begins | UNKNOWN | Record shutdown intention, retain responsibility |
| OFF confirmed with valid ordering | OFF | Clear relevant responsibility and shutdown obligation |
| OFF sent on unreportable channel | UNKNOWN | Record unconfirmed outcome |
| OFF ignored, interrupted or unverifiable | ON if freshly established, otherwise UNKNOWN | Retain failed obligation |
| Proper client completion | Unchanged | Intentionally leave its outputs as they are, subject to unresolved explicit OFF |
| Abnormal completion | Unchanged until observed | Schedule conditional cleanup unless opted out |

Remove the independently mutable `may_be_on` interpretation. Derive the appropriate warning from the evidence, pending operations and obligations.

The existing [OutputState and SafeStateResult types](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/protocols.py:40) are a useful public starting point.

### Operations

| Operation | Principal inputs | Result |
|---|---|---|
| `open_session` | Expected instrument binding, capability version, cleanup policy | Session, inventory, current revision and authorization eligibility |
| `status` | Requested channels and optional measurements | Fresh observations, settings, revisions, unresolved obligations |
| `apply` | Authorization, operation ID, channel, edited fields, optional ON/OFF, expected mode | Final verified readings and individual change outcomes |
| `safe_state` | Instrument binding, request ID, optional channel subset for ordinary OFF | Complete per-channel outcomes and resulting stop revision |
| `begin_preserve` | Authorization and scope | Engine-owned snapshot handle |
| `finish_preserve` | Snapshot handle, normal or exceptional outcome | Restoration report and final output evidence |
| `end_session` | Clean, abnormal, or closing with expected revision | Intentional-leave record or conditional cleanup result |
| `override` | Expected instrument, session, role and generation | Exact revoked session and cleanup outcomes |

A separate `switch` operation is unnecessary. It is `apply` with no edited settings. The public convenience methods remain.

The engine also needs a small admission interface for urgent stop, closing, and explicit re-arm. These may be phases of the operations above.

An operation ID prevents duplicate execution after a lost reply. Keep a bounded record of completed operations per session. A duplicate returns the original historical result, identified as such. It must never resend an ON. Across service restart, reject the old request.

### Errors and results

Distinguish:

- Invalid configuration or request, with no command attempted.
- Wrong instrument or incompatible service.
- Control denied or authorization expired.
- Interrupted by Safe State, closing, replacement or override.
- Instrument rejection or verification mismatch.
- Uncertain execution.
- Partial shutdown or restoration failure.

Every failure after a possible physical change carries the known affected channels and available results.

Extend the existing structured error mapping in [protocol.py:125–148](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/protocol.py:125) so that exceptions retain these details across the wire.

Use one shared validator for Safe State results. The current [checked_safe_state_results](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/scpi_profile.py:512) is a good foundation, but it accepts unexpected channels and merges duplicates. For the new protocol, require the exact expected channel set, exactly once, and reject malformed or contradictory results. Missing evidence never creates confirmation.

### Raw SCPI

This is where I most strongly disagree with B.

The current recognizer compares normalized command strings in [scpi_profile.py:136–143](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/scpi_profile.py:136). The service's query test in [slots.py:62–64](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/slots.py:62) is syntactic.

An engine cannot establish the effects of arbitrary SCPI from the presence or position of `?`.

For protected instruments:

- Expose typed operations.
- Allow only explicitly declared, single, read-only queries where needed.
- Reject arbitrary writes, binary queries, compound commands and undeclared operations.
- Route all public setters through `apply`, including `set_mode()` and `set_level()`.
- Remove the CLI's fallback sequences for plugins that lack the protected contract, currently at [cli_scpi.py:309–317](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/cli_scpi.py:309) and [407–415](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/cli_scpi.py:407).

Leave unrestricted SCPI transport available for unrelated instrument types. Clearly identify any expert standalone transport API as outside this protection.

### Locking and urgent admission

I would use a single serial executor per active protected instrument, with a small admission lock and a priority queue. It need not be a permanently running thread per configured instrument.

Preserve the existing service publication order documented in [slots.py:1–11](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/slots.py:1).

1. `ScopeService._state`
2. `InstrumentSlot.state_lock`, also protecting the engine's admission and published state
3. `ScopeService._pub_lock`

The executor alone owns physical I/O. Never wait for an executor, broker, network operation, callback, completion future or instrument I/O while holding a publication lock. Publish state and invoke listeners after releasing the engine lock.

For protected slots, remove ordinary long-lived broker holds from the physical execution path. Otherwise the priority queue would still be behind a second queue. Preserve the existing broker for other instruments.

The logging adapter currently requests a transport hold in [datalog/sources.py:405–409](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/datalog/sources.py:405). Give it a single coherent status operation for supplies and loads.

**Safe State execution**

1. Receive the request through an independently available control connection.
2. Under the admission lock, increment the epoch, close sensitive admission, invalidate queued sensitive requests and register the stop.
3. Signal the active operation to cancel at its next safe boundary.
4. Finish or invalidate any outstanding conversation. Stop optional measurements and subsequent normal steps.
5. Execute OFF for every required output with bounded retries and permitted resynchronization.
6. Verify each output, recording failures independently.
7. Commit an immutable complete result and update the stop revision.
8. Keep previous authorization invalid. Allow fresh authorization only according to the completed-stop policy.

This reuses the useful idea of the current independent urgent connection in [client.py:699–714](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/client.py:699). Remove its special permission restoration.

Safe State takes priority over all waiting ordinary work. It cannot instantaneously interrupt a physical exchange already in progress. Bound individual exchanges, connection attempts, recovery and overall operation duration. The current request mechanism permits unbounded waiting before `started` in [client.py:224–257](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/client.py:224). Address both admission and execution deadlines.

## 6. Operation-specific rules

### Supply and load changes

Keep the decrease-first ordering in [scpi_profile.py:955–975](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/scpi_profile.py:955). Verify a required decrease before proceeding with an increase.

A fresh state reading of UNKNOWN must be treated as potentially live. If the operation cannot establish a safe ordering, refuse it.

A load mode change requires:

1. Read the actual mode and input state.
2. Validate the requested mode and its accompanying level.
3. If necessary, switch off and confirm.
4. Write and verify the mode.
5. Write and verify the level in that mode.
6. Recheck authorization.
7. Re-enable only when the input was positively ON before the change or ON was explicitly requested.

A level-only change requires the expected mode to match the current instrument mode. The fallback to `_active_load_mode` in [scpi_profile.py:1225–1229](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/scpi_profile.py:1225) is unsuitable as proof.

An `apply(..., on=False)` with additional settings must preserve the useful existing behavior of attempting OFF even if subsequent settings are invalid. The settings portion still requires authorization and sufficient proof of OFF.

### Restoration

Use three phases across the complete restoration scope.

1. **Establish shutdown.** Validate the snapshot and continuing authority before the first physical command. Obtain verified OFF on every participating output that requires setting changes.
2. **Restore and verify.** Restore eligible settings, verifying each commanded setpoint against its actual setpoint query and declared resolution.
3. **Re-enable.** Only after every required restoration has succeeded, the snapshot remains current and normal exit is established.

If automatic ON fails halfway through phase three, attempt OFF on every output already re-enabled by that restoration. Report partial failure and unresolved channels.

The current code restores and re-enables each channel within one loop at [scpi_profile.py:1491–1505](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/scpi_profile.py:1491). That permits an early channel to be running before a later restoration fails.

An unreportable output is never automatically re-enabled. Its settings are never restored without proof of OFF. An untouched switch-only channel can remain untouched. If the body energised such a channel, attempt OFF and report unconfirmed.

A stale snapshot may perform **no restoration writes, including OFF**. Separately, conditional cleanup may still act on outputs for which the session remains responsible.

Initially refuse nested or overlapping preservation scopes on one instrument. Preserve the existing rule that teardown cannot mask the body's original exception.

### Crash cleanup and service recovery

Treat proper completion as an explicit protocol event. A lost socket, interrupted operation, abandoned context, unhandled exception or killed process is abnormal unless the service has already accepted a clean completion.

An outstanding failed OFF survives a clean close and overrides the cleanup opt-out. The opt-out applies to automatic cleanup of intentionally energised outputs.

Record outstanding responsibility before the first potentially effective ON. For recovery across service failure, keep a small durable record keyed by physical binding and instrument identity. Update it before allowing a hazardous action whose recovery depends on it.

On restart, unresolved obligations inhibit new changes until reconciled. Never replay ON. Retry OFF only against a sufficiently verified binding, with no possible newer authoritative owner.

For retirement and registry changes, retain the old binding as a restricted recovery entry until resolved. Block its replacement from gaining write authority over the same endpoint. Current retirement loses that information at [server.py:554–565](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/server.py:554).

An unreportable channel such as CH3 needs an explicit human disposition once OFF has been sent. Record that disposition separately from confirmation. Otherwise an unresolved CH3 would either be silently forgotten or permanently disable ordinary use.

### Desktop closing

The desktop needs a closing state machine.

**Running → Closing requested → Draining → Assessing → Awaiting decision → Completing or Cancelled**

At the first close request, before any modal question:

- Disable new energising actions, including keyboard shortcuts.
- Cancel queued ordinary changes.
- Fence the desktop session at the service.
- Preserve already requested OFF and Safe State operations.
- Reconcile all active operations asynchronously.
- Obtain fresh status and outstanding obligations for every relevant instrument.

Then ask the person what to do.

If the person chooses shutdown, keep the window visible until all requested results are accounted for. A failed result keeps it open. Unreportable results require explicit acknowledgement regardless of who initiated the shutdown.

The existing prompt at [window.py:1048–1057](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/desk/window.py:1048) occurs before this reconciliation. The current panel removal path at [meters_page.py:631–644](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/desk/meters_page.py:631) needs the same treatment.

One additional issue is the time between assessing the first instrument and closing the last. My two-instrument model found four schedules in which independent status reads permitted silent closure after a subsequent external change. Retaining a closing barrier on both eliminated those schedules.

Decide whether the closing guarantee covers the desktop's own pending changes or all cooperating programs. For the latter, hold short, coordinated service barriers across the relevant instruments until the final close decision, with Safe State still permitted. Otherwise show which other program has continuing responsibility and require that to be acknowledged.

The desktop still needs a conservative local record of its sessions, expected inventories and outstanding requests. Losing contact with the service cannot make the unresolved list empty.

### Strict profiles

Compile and validate a protected profile at load time.

- Resolve `default` and channel-specific limits per individual bound.
- Reject missing mandatory limits, nonfinite tolerances, invalid scales, malformed command forms, duplicate normalized channel names and ambiguous state associations.
- Distinguish setpoint queries from measurement queries.
- Require explicit capability declarations for automatic restoration.
- Use strict state and setpoint parsers. Avoid accepting the first number embedded in an arbitrary error response.
- Require a reliable identity validation strategy for protected operation.

The current numeric parser in [scpi_profile.py:444–486](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/scpi_profile.py:444) is intentionally permissive for measurements. I would keep it for measurements and use a narrower parser for safety evidence.

The bundled [OWON profile](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/profiles/owon_spe6103.yaml:7) illustrates another issue. Its identity regex accepts several model numbers while using one set of limits. Verify the applicability of limits to each accepted model before treating the profile as sufficient for that family.

## 7. Test strategy

Use **both bounded exhaustive exploration and Hypothesis stateful testing**. Adding Hypothesis to the development dependencies in [pyproject.toml:62](C:/Users/Patri/OneDrive/Documents/MetriDeck/pyproject.toml:62) is worthwhile.

### Revised invariants

| ID | Invariant |
|---|---|
| I1 | Following completed Safe State, no earlier authorization can cause ON, implicit re-enablement, restoration, or a hazardous setting change. |
| I2 | A current OFF claim has valid instrument evidence, correct binding, valid conversation ordering and no later known invalidating action. |
| I3 | Every possibly effective programmed ON has a current responsible session, an outstanding cleanup obligation, or an explicit intentional-leave disposition. |
| I4 | No restoration setting is written without sufficient OFF evidence. No automatic ON occurs before every required setting is verified. |
| I5 | No silent desktop completion while a relevant output or pending operation requires a decision. |
| I6 | No stale cleanup, restoration, override or retry can act on a replacement instrument or a newer owner's output. |
| I7 | Every accepted shutdown request produces exactly one valid result per expected output, or an explicit complete failure. |
| I8 | No uncertain ON is automatically repeated. No interrupted or unmatched reply supplies evidence. |
| I9 | A reader's ordinary connection lifecycle cannot change control, responsibility or output state. |
| I10 | Every effective setting satisfies the compiled profile limits and the operation's ordering constraints. |
| I11 | Safe State takes the next available execution opportunity, independently of ordinary queue length or client survival. |
| I12 | Repeated requests, delayed events and out-of-order completions cannot regress published state or resurrect authorization. |

I2 must refer to valid evidence. An absolute promise that a display never shows OFF while the physical device is ON is impossible in the presence of external physical changes and communication delay.

I11 is a progress property. Give it explicit assumptions about instrument responsiveness, timeout enforcement and service execution.

### Simulator requirements

The simulator must have independent physical state and independent communication state. The existing [service supply fixture](C:/Users/Patri/OneDrive/Documents/MetriDeck/tests/service/test_output_safety.py:22) and [driver Bench fixture](C:/Users/Patri/OneDrive/Documents/MetriDeck/tests/drivers/test_output_safety.py:20) are useful beginnings.

Add deterministic control over:

- Reservation, byte transmission, instrument receipt, execution, relay transition, response generation and response consumption.
- Exceptions before transmission, during transmission and after complete transmission.
- Ignored writes, delayed execution, duplicate commands and duplicate or partial replies.
- Old commands completing after a new connection opens.
- Independent TCP sessions and serial buffers that survive reopening.
- VISA timeout and unsuccessful clear.
- Identity changes, including a different unit of the same model.
- Front-panel changes and externally modified modes or settings.
- Invalid status registers, stale settings, unsupported queries and missing channels.
- Worker queues, delayed Qt delivery, process termination, socket disappearance and service restart.
- Retirement, replacement, repeated Safe State and concurrent closing.

Keep a chronological trace of decisions, admission, authorization, physical actions, evidence, state publication and cleanup. The simulator's physical truth must never be derived from the engine's output record.

### Exhaustive model

Start with two sessions, two outputs, one optional snapshot, one pending wire action, a replaceable link and a small set of failure events.

Explore distinct states with breadth-first search and retain the shortest counterexample. Model authorization and physical execution as separate transitions. Include stale messages, delayed acknowledgment and an older service incarnation.

Introduce a third client for the reader/override cases once the two-session model is clean.

Use the model to attack the specification itself. It should run without Qt, sockets or the actual driver.

### Hypothesis and integration tests

Use a `RuleBasedStateMachine` against the engine and fault simulator, with deterministic scheduling hooks. Generate operation histories, inject faults and compare to an independent reference model.

Use explicit reproductions for the real service and Qt paths. Do not depend on random thread timing to discover a race already understood.

Convert N1–N19 to permanent positive regressions. Several temporary reproductions deliberately assert defective behavior, so copying them unchanged would preserve the defects.

Run actual incompatible client/service implementations in compatibility tests. The feature suppression approach in [service/test_output_safety.py:568](C:/Users/Patri/OneDrive/Documents/MetriDeck/tests/service/test_output_safety.py:568) does not exercise the historical implementation.

## 8. Order of work

Each step below can produce a green commit. Keep the replacement engine unadvertised until the complete protected path is ready. Add each regression in the same commit that satisfies it.

| Step | Work | What can go |
|---|---|---|
| 1 | Establish the behavioral specification, independent simulator, trace format and bounded model. Retain existing behavior tests. | Nothing in production. |
| 2 | Compile effective profiles, strict verification parsers, common result validation and corrected CLI final-state handling. Fix N14 and N16–N18 independently. | Duplicate GUI limit resolution, untouched Apply fallback and separate permissive result handling. |
| 3 | Harden TCP, serial and VISA conversations. Add explicit link generations, interrupted-send tests and mandatory identity verification. | Hidden reconnect behavior for protected links, stale cached identity and best-effort recovery being treated as proof. |
| 4 | Implement and test the standalone executor against the simulator. Cover operations, admission, Safe State, responsibility and uncertain outcomes. | No public path yet. Extract reusable profile logic from the driver. |
| 5 | Implement preservation, conditional cleanup, retirement recovery and durable unresolved records on the executor. | No public path yet. Test the complete state machine before integration. |
| 6 | Add versioned service operations and the thin client adapter. Include independent urgent admission, session lifecycle, expected-target override and restart tests. Keep the capability private until cutover. | Avoid adding another permanent compatibility layer. |
| 7 | Cut over protected slots, Python API and CLI together. Require the service, reject incompatible paths, and move fake drivers onto the same executor implementation. | Driver-side switching guards, duplicate slot switching, raw protected access, direct migration, public release and unconditional reconnect cleanup. |
| 8 | Cut over the desktop to authoritative results and asynchronous closing. Include removal, busy-window, CH3, stale-event and two-instrument cases. | `_outputs_to_check`, independent responsibility tracking, speculative Apply state, special emergency bookkeeping and automatic regain in queued work. |
| 9 | Remove transitional paths, complete randomized and compatibility verification, publish the capability and update all documentation. | Dead compatibility code and tests whose only purpose was exercising intentionally removed behavior. |

If the public cutover in step 7 would leave the existing desktop with unsafe fallback behavior, keep the new API behind an internal switch through step 8 and enable it once across all clients. Do not ship a mixed-authority intermediate release.

### Keep

- Profile descriptions, command formatting, measurement parsing and compiled channel knowledge.
- Public reading dataclasses, structured errors and existing method names where their behavior remains supportable.
- Service discovery, framing, authentication, subscriber infrastructure, registry checking and generic instrument support.
- Broker behavior for other instruments, particularly conditional revocation in [broker.py:303–333](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/broker.py:303).
- Existing status, lower-before-raise, interrupted-query, busy-panel and crash-cleanup regressions.
- The transport test coverage beginning at [test_transports.py:473](C:/Users/Patri/OneDrive/Documents/MetriDeck/tests/drivers/test_transports.py:473).
- Existing offscreen Qt fixtures and loopback service fixtures.

### Replace or change deliberately

- `_Began`, `_stops`, `_links`, `_on_refused`, `_switched_on`, and the client-side exit registry for protected real connections in [scpi_profile.py:583–597](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/drivers/scpi_profile.py:583).
- `_ended_control`, `_leaving`, `off_asked` and the temporary driver constructed by the service at [slots.py:443](C:/Users/Patri/OneDrive/Documents/MetriDeck/src/metrideck/service/slots.py:443).
- The permissive old-service fallback tests and direct migration tests.
- The test expecting automatic restoration following an explicit own OFF at [service/test_output_safety.py:358](C:/Users/Patri/OneDrive/Documents/MetriDeck/tests/service/test_output_safety.py:358).
- The test expecting restoration of an unreportable output after merely sending OFF at [drivers/test_output_safety.py:580](C:/Users/Patri/OneDrive/Documents/MetriDeck/tests/drivers/test_output_safety.py:580).
- Tests that equate an unreportable channel with a confirmed off channel, especially when evaluating silent closure.

Keep behavioral coverage when changing these expectations. Removing an obsolete mechanism should not remove the underlying safety scenario.

## 9. What software cannot promise

The documentation, particularly [the API guide:61–91](C:/Users/Patri/OneDrive/Documents/MetriDeck/docs/guides/cli-and-python-api.md:61), should distinguish these limitations clearly.

- **Confirmed OFF** means the instrument reported OFF through a valid exchange. It does not establish zero terminal voltage, discharged capacitors, an open physical relay, or electrical isolation.
- **Unconfirmed** means an OFF command was sent to a channel that lacks suitable state reporting. Its physical state remains unknown.
- **Failed** means the requested shutdown could not be established. Communications loss, ignored writes and unresolved earlier execution all qualify.
- Safe State cannot recall bytes already transmitted, interrupt every blocking device call immediately or guarantee a fixed physical shutdown time.
- Client crash cleanup depends on a surviving service, detection of connection loss and a reachable instrument. A whole-machine crash, power loss or service failure may leave outputs on.
- Recovery records provide information for subsequent recovery. They cannot operate hardware while no process is running.
- A software service cannot exclude front-panel changes, independent network controllers, arbitrary vendor tools, older direct clients or other machines.
- Model identification alone may not distinguish two identical units.
- A profile cannot guarantee an instrument's firmware behavior. The bundled SPD and SDL profiles explicitly describe hardware verification as outstanding.
- A clean close accepted just before a process crashes still counts as a clean close. There is no general mechanism for proving the program's subsequent real-world intention.

Where unattended shutdown must survive loss of the computer or instrument communication, the design requires independently operating hardware protection appropriate to the installation. The application must not present Safe State as an emergency-stop safety system.

---

## Final recommendation

Build one authoritative output executor in the service and require it for every real supply and load. Give it exclusive physical communication, instrument-wide authorization, per-output evidence and persistent cleanup responsibility. Retain one writer, multiple readers and unrestricted explicit shutdown requests. Make Safe State a priority operation that invalidates earlier decisions and requires deliberate re-arming. Eliminate protected raw commands and ambiguous ownership transfers. Treat unresolved command execution separately from stale replies. Restore in verified phases across the complete snapshot before re-enabling anything. Implement desktop closure as a service-assisted asynchronous operation. Use a small exhaustive model and Hypothesis against an independent simulator before enabling the new path. Keep the existing switching implementation out of a release until those contracts hold.

## Questions only the user can decide

| Question | My suggested answer |
|---|---|
| Should independent programs be allowed to automate different channels simultaneously? | **No for the first release.** One writing session per instrument, with shared monitoring. |
| Is automatic startup of the local service acceptable for all real supplies and loads? | **Yes.** This is the simplest way to provide consistent crash protection. |
| May incompatible versions and unsupported raw operations be refused? | **Yes.** Require an upgrade for protected instrument control. |
| Should an explicit OFF inside `preserved()` prevent automatic re-enablement, even when the same program issued it? | **Yes.** Only internal temporary OFF steps may preserve the original re-enable intention. |
| Should Safe State require deliberate re-arming afterward? | **Yes.** A new desktop action after observing the result or an explicit new script authorization. |
| Should closing the desktop account for outputs controlled by other programs? | **Yes.** Identify the programs and affected channels, and ask before leaving them running. Do not silently interrupt unrelated automation. |
| How should CH3 and similar unreportable outputs affect closing and future use? | **Require explicit acknowledgement after a potentially live or unconfirmed shutdown.** Retain UNKNOWN as the state. |
| Should automatic recovery after service restart attempt to switch off previously managed outputs? | **Yes, when identity and exclusive authority can be established.** Otherwise inhibit changes and report the unresolved condition. |

## Three risks I would watch most

1. **False proof of shutdown.** A perfectly fresh OFF reply can coexist with an older ON still awaiting execution. This is the most important instrument-specific assumption to establish.
2. **Accidental renewal of authority.** A queued click, reconnect, restoration, retry or compatibility fallback can silently turn an old decision into a newly authorized one.
3. **Disappearing responsibility.** Service restart, slot replacement, ordinary close and ownership transitions must never silently discard an unresolved obligation or apply it to somebody else's newer output.