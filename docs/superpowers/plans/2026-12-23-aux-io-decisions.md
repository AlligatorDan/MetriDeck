# Decisions made while building the I/O boards

The 90 points on which the [plan](2026-12-23-aux-io.md) and the [design](../specs/2026-12-23-aux-io-controller-design.md) left something open, or
something else was done than they say. Each entry gives what was decided, why, and what it costs if that was wrong.
The owner has not confirmed them one by one, except where it says so. K numbers are entries in the [known issues](../../known-issues.md).

## Before the first task

- work in the main folder on feat/aux-io, no separate worktree — it is a feature branch of its own, the owner's two untracked folders stay untouched — nothing lost if wrong.

## Task 1

- extra setting `eol` ("\n", "\r\n", "\r"), and lines from a board end at either \r or \n — existing firmware can stay as it is (design goal 2) — one setting more to document.
- an input that is in none of the reads is refused, too — it would never have a value — a file with a forgotten input is not loaded.
- a value is rounded as its command carries it ({value:.0f}) before it is sent, checked and shown — else a fine value would "fail" its read-back — `set(fan, 40.4)` says 40.
- numbers without exponent on the wire; readings of the model empty until the desktop part (the Log would offer them).

## Task 2

- when the board does not answer `identify` after a missed reply, the link closes and says `lost`; it is the controller that opens it anew — one place decides when to try again — none.
- `Scripted` lives in rig.py from the start (Task 11 wanted it there); `give_up()` added, so closing does not wait 10 s for a silent board; the same wrong answer three times in a row is `another board`, without waiting 10 s.

## Tasks 4 and 5

- built and committed together — it is one state machine, and Task 5's tests decide how Task 4's code has to look — one larger commit to review.
- controller.py is below 900 lines because the thread (worker.py), contact (contact.py), one output's state (output.py), errors and the note (journal.py) are modules of their own, about 400 lines more — each is a unit of its own; the plan's 900 was for one file — the total for this part is about 1,300 lines instead of 900.
- a safe value that did not take is sent a second time within the same call, so set(off) succeeds if the first one was lost — the design allows it for safe values — none.
- refresh() never fails; what is wrong is in the view (contact, last_error) — `io status` has to work without contact — a script that relies on refresh() raising would not notice; read() does raise.
- an unused board is still read for 30 s after the last program, until the connection closes — else the next command 5 s later would find "contact lost" — a few more exchanges.
- the note is written on the thread of whoever asks, not on the controller's — a slow disk never holds up a sign of life or a safe value — none.
- a common clock steady() (CLOCK_BOOTTIME on Linux) — Linux's other clocks stop while the PC sleeps, so an hour's sleep would not be noticed — none.
- errors: the same one within 60 s is one entry with a count, even if another came in between — else two alternating errors fill the list — none.

## Task 6

- the list also has pairs (a fault and one believable wrong reply 1 to 3 exchanges later), contact lost for 1 and 5 s, an answer the program never gets, and faults after the program has ended — the agreed fault model has them, and the plan's list missed "one read is enough" — runs 6 s with -n 10.
- a set that the board acknowledged is taken as done after one reading that fits; if its reply was missing, two — the design says "reads the output"; a wrong reading on top of an ignored command comes out within a second, and everything goes safe — for that second a script may believe in a value that is not there.

## Task 7

- the I/O part of the service is a module of its own, service/boards.py — server.py has 1,700 lines already — nothing if wrong, only where code stands.
- the slot's field is `slot.board`, not `slot.io` — `slot.io` is already the lock of the slot's port — none.
- `decided_at` is `auxio.contact.steady()`, not `perf_counter()` — the controller's own clock, the same on Windows; on Linux it goes on while the PC sleeps — none.
- a Safe State goes on a short connection of its own, or on the program's connection if there is none to be had — so that a long `check_timer` does not hold it up — a few ms more.
- the registration's `open_link` of an I/O board refuses instead of opening — the controller opens its board from its own description, so that nobody else can reach it — a plugin that wants the raw port has to open it itself.
- `stop_from` also takes the names of the outputs — else an unusable answer could not name them — none.

## Task 8

- "cannot be logged yet" stands in datalog/definition.py, not in cli.py — the definition is checked before the CLI looks at the instruments, and the desktop's log uses the same check — none.
- settings (`options`) that differ from those a real board was added with are refused instead of ignored — a script that asks for timeout_s: 1 must not silently get 2 — a script has to change the registered instrument.
- after a test, a board that another program controls by then is left alone — making it safe would take it from that program — its outputs are then that program's.

## Task 9

- the tests are in tests/service/test_io_cli.py, not tests/auxio/test_cli.py — they need the service's fixtures — none.
- `io errors` shows what was attempted ("dut_power = on: the board said: interlock") instead of a column with the channel alone — it says more in the same space — none.
- a command that fails after it took control makes the whole board safe (end of a program that failed); one refused before that (a typo, a wrong value) changes nothing — decision 10: a program has the whole board — an output left on by an earlier command goes off when a later one is refused by the board.
- `io try` refuses a port the service has open or is trying to reach (any state but closed) — two programs would take each other's answers — the user has to stop the service first if the board is lost.
- `meter`, `psu`, `load` with an I/O board say "use metrideck io" — it was an AttributeError — none.

## Task 10

- three description files (mega-text, nucleo-text, pi-text) instead of one bench-fixture.yaml — the check with swapped COM ports needs boards that say different names, and nothing has to be edited at the bench; a test keeps them otherwise the same — none.
- the sketch is also compiled with g++ and run on Linux, with a small stand-in for the Arduino core (tests/auxio/arduino) — it cannot be compiled for the boards here, and a mistake in it would cost the owner's time at the bench — about 90 lines of test code to keep.
- the review comes before the check on the boards, not after it — it needs no boards, and what it finds is then fixed before the owner spends time on the check — what the check changes afterwards is reviewed with Task 12.

## Review 1

- an answer to `identify` that does not fit is waited out for the full 10 s, no shortcut after three equal wrong ones — a board may say the same line several times while it starts — a really wrong board is refused after 10 s instead of about 1 s.
- the count of safe values sent again by itself starts anew with each new connection and each `set` — it is there against an endless fight with a front panel, not against a loose cable — a board that breaks contact again and again is switched each time.
- the end of a program that crashed is as urgent as a Safe State and cuts short what other programs are reading — its relay must not wait for a slow read — another program's read may end with "cut short".
- the service is not kept alive for outputs left on at a board without a readable description or registration; it says so in the log and in `metrideck status` — it could do nothing for them — they stay on until the file is corrected or the board is added again.
- `io read` asks a second time after one lost answer, and a value that never came is the fault `stale` — one garbled line must not end a script, and a missing value must not look like none — an answer may take twice as long.
- programs get the description from the running service (new request `io_describe`), not from their own file — limits and names would differ from what the service does — one more request per connection.
- what the reviewer declined to judge stands: a refused change that a script catches; `readback: none` after a restart; one wrong reading on top of an ignored command; long `pacing_ms`; the sketch not compiled with the Arduino tools — each is in the guide, in the design or comes out at the check — see there.
- while an output may be away from its safe value, a lost board is tried every 2 s, not 2, 5, 10, 30 s as planned — a relay on a board without a timer stayed on for up to 30 s after the cable was plugged in again — a few more attempts to connect.

## Astra's review

- C5 (an output without readback is reported as safe) fixed as far as the approved design goes: `io safe` says it is not confirmed and exits with 2, `io check` and the pytest plugin say so; the next program is not kept from the board — the design has such outputs confirmed by a person only after ON — a relay that ignored its OFF and cannot say so is only a line of text to the next program.
- C9 (an old line in the buffer taken for the board's name) declined, K33 — the serial buffer is emptied at each open, a new TCP connection starts empty, and another board that gives exactly the expected name is no believable wrong reply — a board swapped for one with the same name is not noticed.
- C13 (damaged note file) declined, K31 — it is written in one step, damage to files is outside the fault model, supplies do the same (K17), and the first change makes everything safe first — after a crash AND a damaged file, a relay stays on until a program changes something.
- C11, `nan` as an explicit word of a description file stays allowed — it is what the file says, and `nan` as a number is the fault `invalid` — none.
- C14, a board removed from the list: its owner may go on until it ends, all others can only look and make safe — taking it away in the middle of a test would be a Safe State nobody asked for — the board leaves the list later than the user expects.
- one matching reading after an acknowledged change is enough (K34), two agreeing ones only after errors — the acknowledgement is the other evidence — one believable wrong reply right after an ignored change is noticed at the next poll, not at once.
- a changed description file also counts if the board cannot be reached with the old one, as long as it still has every output on record — else a wrong port setting in the file could never be corrected — the new safe values count for what the old file switched on.
- the number for `rearm` starts at random instead of being kept on disk — nothing more to write during a Safe State — an old number fits by chance once in about 3e14.

## Task 11

- an address such as `register: 40005` is taken as it stands (0 to 65535 are all real addresses, and some modules use those), and only one beyond 65535 is refused; if the module says "illegal data address", the error adds that a manual's 40005 is `register: 4` — refusing it would shut out real modules — somebody who copies the manual's number finds out when the module refuses, not when the file is loaded.
- `device_id: 255` is allowed over TCP — many network devices only answer that — none.
- on RTU no other question of the same function goes to a module while an earlier answer is missing, until that has come or 2 x reply_timeout_ms are over — messages have no number there, and "coil 0 is on" would be taken for "coil 8 is on" — reading may pause for up to 1 s after a lost message; a command never waits. A module slower than about three times reply_timeout_ms can still be misread.
- gateway refusals 10 and 11 count as no reply (the module itself said nothing), 4 and 5 as "nobody knows whether it was done" — else a gateway in front of a dead module would keep contact open — none.
- an action writes one coil or register: `value`, or one parameter; an action may not write where an output is — it would change the output behind its back — a file that has both has to drop the action.
- a file without `identify` and without anything that can be read is refused — nobody could tell whether the module is there — a write-only module needs an `identify`.
- links have two hooks set by the controller, `hurry` (no second question while a Safe State waits) and `missed` (the first failure of a read that then worked is logged, too) — the owner wants every error logged — two attributes.

## Task 12

- `open_link` lives in auxio/link.py, not in auxio/__init__.py — profile, textlink and modbus import each other's parts, and importing them from the package's __init__ would be circular — nothing if wrong (one import line).
- the simulated board's side of both languages is auxio/sim_language.py — sim.py would have had 420 lines — nothing.
- test_errors_of_a_module_in_words_and_hex looks for `01 06 00 28 00 00` (heater = 0), not `01 90` — the first change after a connection makes everything safe first, and the module refuses that already, so the program's 40 % never goes out — nothing.
- CLI tests are in tests/service/test_io_cli.py (there is no tests/auxio/test_cli.py) — nothing.
- two description files, mega-modbus.yaml and pi-modbus.yaml, instead of one relay-module.yaml — the connection is not a setting, and each needs an `identify` of its own so that swapped boards are noticed — one file more.
- service tests use MODULE (the fixture board as a Modbus module) instead of MODBUS — then the same test runs word for word on both — nothing.
- found by the fault list, fixed with a named test each: (a) after a missing reply one reading no longer confirms a value that was set (a board that restarted right after the command, and one wrong reading, had the program told "on" while it was off), also for text boards; (b) nothing is confirmed once the board's timer may have run out since the reading; (c) RTU: after one quick late answer the next one is waited for as long as any other — a second question after a lost reply, and up to 1 s of waiting before another question on a slow RTU module.
- pymodbus is held at 3.12.x (`<3.13`, the plan said `<3.14`) — 3.13 has another interface, and CI would have taken it — the comparison has to be adapted for a newer one some day.

## Review 2

- a refused block is halved until each part is read or is one channel, and stays split until the next connection; refusals 1 (function) and 6 (busy) do not split — they say nothing about the address — a module that says "busy" for one bad probe still takes its neighbours with it.
- numbers with a leading zero are refused in every description file, text boards too (`off: 00` was sent as `0`) — a file that relied on that needs quotes.
- `min_poll_hz` is the least that EACH MODULE hears — **wrong, corrected by the owner on 2026-12-24:** the opposite was meant, see "`min_poll_ms`" below.
- each module is asked twice within `timeout_s`, four times with `keepalive: any`, however long `poll_s` is — else contact would be lost by itself — nothing.
- contact is lost when no module answers; an output that may be on, on a module without an answer for `timeout_s`, makes everything safe; a dead module without such an output is a fault only — the review's C1 — a script goes on with stale sensors, and has to look at them.
- `identify` stays strict on a new connection even if other modules answer — it protects against swapped cables — K36.
- with several modules a read is not repeated at once by the link; the others come first, and whoever wants the value asks again — else one dead module takes 1 s each time — nothing.

## Task 13

- `safe_bench` returns `BenchStop` (results, which instruments are locked and by which commands, record errors), not only a list — `metrideck safe` has to name the `rearm` commands and a lock that is not on record; `bench_safe_state()` still returns the list — nothing.
- `metrideck safe` ends with 2 also for an output that cannot report itself (as `io safe` does; `psu safe` alone ends with 0) — "something may still be on" — a supply with a blind output always gives 2 until somebody changes the rule.
- an instrument in the list that the service does not have, a plugin's supply, and what is on record for an instrument no longer in the list count as `failed` ("not reached") — the command promises the whole bench — exit code 2 although it may be off.
- `metrideck -i NAME safe` and `metrideck --fake safe` are refused, with the right command named — the one would switch off more than was asked for, the other nothing — nothing.
- when the service stops, supplies end side by side (before: one after the other, 30 s each, and only then the boards), and the boards at the same time in the order of a Safe State; an engine that is closed already no longer keeps the boards from being made safe — nothing.
- CLI tests are in tests/service/test_bench_safe.py (the brief names tests/auxio/test_cli.py, which does not exist) — nothing.

## Task 14

- an output that cannot report itself counts as off once it was told so — otherwise every failing program with an SPD3303X costs 2 s — a relay can open under load if that OFF was ignored.
- a supply opened with `keep_outputs_on` is not waited for once its program has gone (nobody answers for it any more); while its program is still connected it costs 2 s — nothing.
- a program that wants the board while the last one is still being cleaned up after waits its turn instead of being refused with "controlled by ..."; a change of control counts from the moment the program ended — a script that retries at once — nothing.
- `io safe` cuts the wait short, `metrideck safe` does not — whoever makes one board safe wants it now; the bench-wide one has its own order — a relay may open under load after `io safe`.
- the answer reads "goes safe once this program's supplies and loads are off, 2 s later at most" (brief: "... supplies are off, 2 s at the latest") — loads count too — nothing.

## Last review

- Supplies left on on purpose stay on when the service stops, and the relay opens under load — only the documents are corrected (K46), the behaviour stays as in v0.4.0; confirmed by the owner on 2026-12-24 — a relay opens under load at a stop if a program left its supply on on purpose.
- `instruments forget` works only for what is no longer in the instrument list, and keeps the lock of a Safe State — for everything in the list there are Safe State and `rearm` — somebody who adds the board again on the old port still has to run `io rearm`.
- a board whose options do not fit is left out with an error, and `metrideck safe` counts it as failed — the other instruments must go on working — exit code 2 although that board may be off.
- Left open by the reviewer: real boards, serial timing and the sketches: stands, that is the agreed check at the bench — what only real hardware shows is not known yet.
- Left open by the reviewer: shutting down or signing out of Windows while a relay is on: not tried; a board with a timer goes safe by itself, one without may stay on, as the guide says of a PC that dies — a user may expect a normal shutdown to switch off.
- Left open by the reviewer: `metrideck safe` with a very slow disk: stands, relays wait 2 s at most for the supplies, and only the answers come late (seen with 1.3 s and more for each write) — a slow answer.
- Left open by the reviewer: plan, older tests and K31 to K45 not read: stands, the first two reviews covered them, and K42 was corrected — a mistake there would be one in a text.

## `min_poll_ms` (the owner, 2026-12-24)

- The owner: some Modbus devices have a shortest time between polls, such as 400 ms, and are overloaded otherwise; in ms, 100 by default. It takes the place of `min_poll_hz`.
- it counts for each message to a module, from the start of one to the start of the next, and for each module by itself — a device does not care why it is asked — reading many separate channels of one module takes longer than `poll_s`.
- a Safe State keeps to it, too — a command that an overloaded module misses is worse than one that comes 0.4 s later, and what is away from safe goes first — with 100 ms, the last of 16 relays of one module goes off after 1.6 s.
- a quarter of `timeout_s` at most, and the message says which `timeout_s` it takes — one lost message must not use up the time — a device that needs 1 s between polls needs `timeout_s: 4`.
- while a module has its pause, the others on the cable are asked, and a value counts as old only after twice the time that reading everything takes — nothing.
- when the service stops, each board gets 5 s and three times what its file adds (pauses, `settle_ms`) — else a slow one would be left half safe — a stop can take that much longer if such a board does not answer properly.

## Neon's review (2026-12-24)

- The owner: all 17 findings are fixed, then Neon looks again.
- **Corrected: `readback: none` after a restart.** Review 1 let it stand that such an output just stays "told" after a short interruption, and said that the guide says so. It did not; the design and the guide say the opposite, and they are right: everything is made safe — nobody knows whether it is still on — a script with such an output on loses control at each short interruption of the connection.
- once contact is lost with `keepalive: any`, nothing is sent for 1.1 times `timeout_s` and 0.3 s, a Safe State included — a board that hears but cannot be heard would never go safe while it is asked; pressing Safe State again and again would keep it on, too — a board that comes back sooner is made safe that much later.
- the timer of such a board has run out after twice `timeout_s` at the latest, not after once — until contact counts as lost, MetriDeck has to ask whether the board is there — written in the guide.
- `instruments forget` goes by model and port, not by port alone, and asks for `--model` if several models left something on there — one yes of a person is about one instrument — nothing.
- a board that cannot be used is looked at again with each `status`, each attempt to open it and each `metrideck safe` (after everything else is safe), for 0.3 s at most — the owner's disk can stall for more than a minute, and whoever waits longer for the status takes the service for dead — a corrected file may count one command later.
- **Corrected: a `pytest` test that only reads switches nothing off afterwards**, also if it fails — "only looking at a board never switches anything" goes before "everything safe after each test" — what `metrideck io set` has left on stays on during a run that only reads.
- with a mistake in the description file `io status`, `read`, `errors`, `safe` and `rearm` still only name the mistake if no program uses the board (guide, K47) — `metrideck status` and `metrideck safe` do not need the file, and the mistake has to be corrected anyway — one more step for the user.
- the description on record is left out if the board's options do not fit it any more — otherwise a corrected file would never count — an output that only the old file had is no longer switched; the log says so.

## Neon's second review (2026-12-24)

- 15 findings, all fixed or written down. Neon's verdict at `11d895c`: the check with LEDs can go ahead, no pull request yet.
- **A test that makes up boards and faults** (`tests/auxio/test_any_board.py`) stands next to the tests for single findings: random description files, random faults, one rule — nothing stays on for longer than twice `timeout_s` once nobody is sure of it — the reviews kept finding combinations nobody had thought of — it found 180 failures in 6,000 healthy boards and 374 in 12,000 faults at first, and none in 24,000 and 56,000 at the end. The suite runs 200 of each, always the same.
- the time without contact counts from the last answer that said what the outputs do, across connections, and `boot_delay_ms` is part of it — a connection that breaks again and again kept a board on for good — a board that takes `timeout_s` to start loses its script at each interruption.
- one of several modules that cannot be heard is left alone, like a whole board: once, for 1.1 times `timeout_s` and 0.3 s after the last message to it, and only if an output on it was away from safe — its timer would never run out otherwise — it is made safe that much later if it only did not answer for a while.
- a block of addresses that is refused is split by one message at a time, and what was learned stays until the board has been closed on purpose — splitting it in one go took so long with `min_poll_ms` that contact was lost, and it began anew each time — a module that was repaired meanwhile is read in more messages than it needs until then.
- before each question of a round, what is to be safe is made safe — a round can take many seconds with `min_poll_ms` — a `set` of a program still waits for the end of the round (K50).
- after an interruption, what is owed is sent before anything is read, and a safe value at which the connection broke goes last — one relay that resets the USB would have kept all others on — nothing.
- description files are read without a lock; whoever opens a board waits 0.3 s at most, and gets the old description if the disk hangs — the owner's disk does — a changed file may count one program later.
- `metrideck status` shows the boards like supplies: who controls one, what is away from safe, the note.
- the first `io status` of a Mega with Modbus after a crash of the service may fail (K51): `patience` stays as it is — a longer one would keep the timer of a mute board going — one more command for the user at the bench check.
- `SILENCE_MS` in the Modbus test program is 10 instead of 5 — a USB adapter may put gaps of a few ms into a message — nothing, as MetriDeck waits 100 ms between two messages anyway.

## Decisions of the owner on 2026-12-25

- The check on real boards cannot be done at present. It is on the roadmap's list of open bench checks, without a date.
- **A warning before the service stops** (K46): `metrideck service --stop` refuses, and the tray icon asks, while a supply or load would stay on and an I/O board is connected.
  - It refuses instead of only saying so — a warning that comes together with the relay's click helps nobody, and programs that are connected are treated the same way already — a script that stops the service needs `--force`.
  - Also if everything on the board is safe already — the owner agreed to "while a supply is on and an I/O board is connected" — one `--force` more than needed.
  - Supplies and loads are asked again first, for 1 s at most and only over a connection that is there — the last answer may be hours old, and somebody may have pressed a button — a supply nobody has opened since the service started is not known to be on, and is not warned of.
  - An output that only waits for a person's word (`confirm-off`) does not count — otherwise `metrideck safe` would not help, and the service could only be stopped with `--force`.
  - What a connected program answers for does not count, as it goes off in the right order, unless it asked to be left on (`keep_outputs_on`).
  - Stopping for being idle asks nobody: it does not happen while something on a board is away from its safe value.

## Neon's third review, and the end of the rounds (2026-12-25)

- 15 findings. The owner agreed to stop fixing one at a time: **tests first** that find such things by themselves, **allow less** in the description file, **fix all of them together**, and **run the board programs** against MetriDeck on a PC. The work is finished when a large random run is clean. Then a pull request labelled "tested with simulators only"; merging and releasing wait for the owner.
- **One rule for every output nobody is sure of** (`Watch._look_who_is_unsure_locked`), whatever the reason, instead of one for each kind of fault: after `timeout_s` everything is made safe, after one more round the board is left alone until its timer has run out — each earlier rule had a gap next to it — a board that is only slow for longer than that loses its script.
- **Refused now:** a printed line or an error that could be an answer, `keepalive` without `reply`, `pacing_ms` or a baud rate at which not all modules can be asked four times in `timeout_s`, `stale_s` shorter than two answers, a fault word of an output that is also a value, `safe` without `reply` beside an output that cannot report itself, a file with nothing in it — none of them could work reliably — a file that seemed to work may be refused, with the reason and the limit.
- **A safe value without a `reply`, for an output that cannot report itself**, is sent again after an interruption unless the board has answered something since — it may have been sent into a dead cable — it may arrive twice.
- **Whoever waits for one output looks at the others meanwhile**, asks for them and reads what is printed — a slow output, or a line that comes only every second, used up the time the others had — a wait can take one `reply_timeout_ms` longer.
- **A module that has not answered once is asked again at once** if one of its outputs is on, whatever else is being read — otherwise the rest of a long round used up its `timeout_s` — nothing.
- **Modbus RTU keeps a queue for each module** of what it has not answered yet: an answer belongs to the oldest question that it fits — with one flag for each kind of question, a slow module's answer was taken for the next one's. Nothing leaves the queue because of the time, only because something later has been answered: after twice `reply_timeout_ms` a question is no longer waited for, but its answer may still come — a limit in time, of whatever length, let a value from before a command pass for the one after it if the module was slower than that — an answer that takes more than twice as long as `reply_timeout_ms` can still be taken for the one about another channel (K38). To drop every reading that is not certain was tried: inputs then showed `stale` for seconds after each lost message, on modules that work.
- **An output that was away from its safe value is only safe once that value has been sent**, and it has been read since. Until then it did not matter how it got there: two readings were enough — on a serial cable, both may be late answers about another channel, but the answer to a command cannot be mistaken — one more command after a `set` that failed and still reads safe.
- **After many lost messages a Modbus RTU module is asked as often as `min_poll_ms` allows**, until everything that it has not answered is behind it — as far as anybody knows, it may still answer a command that was lost minutes ago, and a command that looks the same was reported as uncertain for as many rounds of `poll_s` as messages had been lost: after one bad minute, for minutes — for some seconds (one answer for each lost message, at most 1000) such a module is asked more often than every `poll_s`, and until then a `set` can still end as uncertain (K38). With several modules all of them are read in turn meanwhile, so it can take minutes if the pauses are long: simpler than a special order for a rare case, and no reading gets too old.
- **The same command once more puts nothing in doubt** that was read after the first one was answered (`_Owed.done`) — a safe value is repeated until it is confirmed, and with many lost messages each repetition made the readings doubtful again: the output was at its safe value, and nobody would believe it — nothing.
- **Asking a board who it is, after its connection broke, lasts no longer than an output may be in doubt**, with `keepalive: any` — each of these questions starts the timer of its firmware anew — a board that is slow to start has less time to answer, and is asked again after its timer has run out.
- **A sign of life asks for the output that could not be read**, then for what nobody has looked at for the longest time, and no longer always for the first address of the module — with the longest pause allowed (`min_poll_ms` is a quarter of `timeout_s`) every message to a module is a sign of life, and an output whose answer was garbled once was never asked for again — nothing.
- **A module that has missed two questions is asked once more before `timeout_s` is over**, also if another one could be asked just then — it had been meant so, but a long round of the others pushed it aside, and one late answer made two missing ones — the others wait for one `reply_timeout_ms`.
- **How long it takes at least to read everything is worked out from the file** (`Talk._look_takes`) — before the first round was over, nobody knew it, and with many addresses and long pauses each reading was too old before the next one came: one lost message was enough to make everything safe — that nobody has looked at an output is noticed later on such a module, after twice that time.
- **While an output may be on and the board is lost, it is tried every 2 s**, also if somebody asked for that only after the last attempt — the next attempt could be 30 s away — nothing.
- **A round of readings that was cut short does not say how long a round takes**, and a message that was on its way when a module is to be left alone starts that time anew — readings looked old too late, and the timer of a module was kept going once more — nothing.
- **Three random tests** besides the tests for single findings: any file, any board and any fault, also minutes of lost messages (`test_any_board.py`), any bench at the moment when the service stops (`tests/service/test_stop_at_any_time.py`), and the programs of `tools/io_boards` on cables with random faults, in real time (`test_programs_and_faults.py`; the Arduino sketches are compiled for the PC, on Linux only). The suite runs a few hundred cases, always the same; CI runs more; `METRIDECK_RANDOM_BOARDS`, `METRIDECK_RANDOM_STOPS` and `METRIDECK_RANDOM_CABLES` set how many.
- Each safeguard that came out of this was taken out again once, to see that a test notices. Two of them did nothing, and are gone.
- For the warning before a stop, what does not answer counts as it was seen last (`LastSeen`), however often somebody asks, and only what has answered is left to the end of its program — random stops showed that a second `--stop` went through without the warning that had refused the first, and that a question given up in time counted as an answer — whoever has switched off at the instrument itself, while it could not be reached, is told that it may be on.
- What a program leaves on in the very moment of a stop is not warned of (K46) — a window of milliseconds — nothing.

## Small findings of the reviews that were left as they are

- `io status` of a board that does not answer takes up to 20 s (its attempt to connect waits 10 s).
- `instruments add` says "the running service will use it after a restart" also if no service is running (older than this branch).
- drivers/loader.py reads a description file twice (id, then all).
- `io check` ends with a second all_safe() after the board went safe by itself.
- `io safe NAME` fails if the description file has a mistake and no program uses the board; `metrideck safe` works (K47).
- a Safe State at the moment when a changed description file is taken over can miss the board; the answer is `failed` (K48).
- `_access.close(s)` in `controller._end` is not in a `finally`; nothing was found that triggers it.
