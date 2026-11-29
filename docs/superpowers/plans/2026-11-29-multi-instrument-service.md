# Multi-instrument Service (Plan 2 of 5) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The FreeScope service shares every configured instrument (the Hantek plus Fluke 123s), each with its own lock, so the CLI, pytest, scripts and (in Plan 3) the GUI can use several instruments at once; the CLI gains `-i`, `status` and `instruments`; pytest gains an `instrument()` fixture.

**Architecture:** The Hantek path of `ScopeService` stays as it is (A1). Each configured Fluke becomes an `InstrumentSlot` with its own `Broker`, I/O mutex and `SerialLink`; a connection names its instrument at `hello` and every op on that connection goes to that slot. Every Fluke operation that must not be split — an exchange, programming a setup, a reset/default plus its settle and resync — is one service-side call, so a client that dies can never leave the meter half-done for the next holder. Client side, `ServiceFlukeLink` implements Plan 1's `FlukeLink` over the existing request/reply socket, so `Fluke123` is unchanged apart from the two calls Task 3 names.

**Tech Stack:** Python 3.10, the existing loopback TCP service protocol, pyserial (Fluke slots only), click, pytest.

**Spec:** `docs/superpowers/specs/2026-11-29-multi-instrument-design.md` (sections 5.1, 5.2, 5.4, 5.8, 6). **Depends on:** Plan 1 (`docs/superpowers/plans/2026-11-29-fluke-123-driver.md`) — `FlukeLink`, `Reply`, `SerialLink`, `fake_link`, `FakeFluke123Port`, `Fluke123`.

## Global Constraints

- **Protocol 1 is frozen (A1).** A `hello` or `subscribe` without `"protocol": 2` gets exactly today's replies, `status` shape and events: `usb`, `resource`, `holder`, `waiting`, and a `clients` roster containing **Hantek connections only**. Everything new is visible only to protocol-2 requests. All existing tests under `tests/` pass unchanged after every task.
- The Hantek `TransferGuard`, `_usb_op`, `_open_usb`, `_close_usb`, `_cleanup` code paths are not restructured; new code sits beside them. USB is closed when the last **Hantek** connection leaves; the idle stop of the whole service still counts **all** connections.
- One connection = one instrument. A program using two instruments opens two connections.
- `PROTOCOL = 2`. Instrument ids: `"hantek"` always (model `dso2d15`); configured ids from `%APPDATA%\freescope\instruments.json` (env `FREESCOPE_INSTRUMENTS`, resolved to an absolute path by whoever reads it, and passed absolute to the service process by `launch.start_service`).
- Lock order (never acquired in the other direction): `service._state` → `slot.state_lock` → `service._pub_lock`. A slot's I/O mutex (`slot.io`) is never held while taking any of those three; status snapshots read only `slot.state_lock`-protected fields, so a 20 s screen transfer never blocks `status`, discovery or events.
- A Fluke slot opens its COM port on the first op and closes it (restoring 1200 baud via `SerialLink.close`) after `FLUKE_IDLE_CLOSE_S = 30.0` s with no holder and no waiter, on removal, and on service stop.
- Request budgets (client socket deadline per Fluke request, counted from when the service starts the op — waiting in the slot's queue stays unbounded with `waiting` notices, as today): exchange = `2 × reply deadline + 10 s` (Plan 1 reply deadlines: 60 s SCREEN, 10 s otherwise; ×2 covers the one `retry_rejected` resend), `fluke_identity` (may open the port) = 40 s, `fluke_program_setup` = 40 s, `fluke_settle_command` = 40 s, `fluke_resync` = 40 s. The service rejects an explicit `timeout_s` outside (0, 120].
- Only `kind == "gui"` clients may `override` (as today), per instrument; an override never interrupts an operation in progress — it takes effect when the slot's I/O mutex is free.
- Commit identity: `git -c user.name="Patrick Murray" -c user.email=scope-desk@example.invalid commit …`; trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **Old service, new client** (service started before an upgrade): asking it for a Fluke fails promptly with "the running FreeScope service is older than this FreeScope; restart it" — even while someone holds the Hantek — and never takes the Hantek lock (Task 3 `test_old_service_refuses_instrument_cleanly`).
2. **Client killed mid Fluke op** (Ctrl-C, crash): the service finishes or aborts the transaction itself, frees the lock, and the next client's command works (Task 2 `test_client_dies_during_exchange`).
3. **Instrument removed or re-pointed while in use**: the holder finishes, queued clients get "instrument removed", no new client binds to the old port, a same-id replacement only opens after the old port is closed (Task 4 `test_reload_retires_held_slot`, `test_reload_replaces_same_id`).
4. **COM6 taken by another program** (FlukeView, Plan 1 `--direct`): the slot reports `"error"` with the OS message, the service keeps serving, and the next op retries (Task 2 `test_port_busy_is_reported_and_retried`).
5. **Two programs on two instruments at once**: pytest holds the Hantek while a CLI uses the Fluke; neither waits (Task 2 `test_independent_locks`), and a Fluke-only pytest run never holds the Hantek (Task 7 `test_fluke_only_run_leaves_hantek_free`).

---

### Task 1: Model descriptions and the instrument registry

**Files:**
- Create: `src/freescope/instruments/models.py`, `src/freescope/instruments/registry.py`
- Modify: `src/freescope/service/launch.py` (`start_service` puts the absolute `instruments_path()` in the child's `FREESCOPE_INSTRUMENTS`)
- Test: `tests/instruments/test_registry.py` (create `tests/instruments/__init__.py`)

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class ModelDescription: id: str; display_name: str; connection: Literal["usb", "serial"]; channels: tuple[str, ...]; captures: frozenset[str]; readings: tuple[str, ...]; actions: frozenset[str]; has_generator: bool; decodable_setup: bool; addable: bool`
  - `MODELS: dict[str, ModelDescription]`: `"dso2d15"` (`"Hantek DSO2D15"`, usb, `("CH1", "CH2")`, `{"normal"}`, readings `tuple(f"ch{c}.{i}" for c in (1, 2) for i in hw.MEASURE_ITEMS)`, actions = every existing `freescope-cli` command name, True, False, addable False) and `"fluke123"` (`"Fluke 123"`, serial, `("A", "B")`, `{"normal", "minmax", "trend"}`, `tuple(Fluke123.READING_FIELDS)`, `{"capture", "measure", "watch", "fluke", "log"}`, False, True, True). CLI capability checks (Task 5) use `actions` only for non-Hantek models; Hantek commands are never restricted.
  - `@dataclass(frozen=True) class InstrumentConfig: id: str; model: str; port: str | None`; `HANTEK = InstrumentConfig("hantek", "dso2d15", None)`
  - `def normalize_port(port: str) -> str` (strip a leading `\\.\`, upper-case: `com6` → `COM6`)
  - `def instruments_path() -> Path` (env value made absolute against the current directory, else `%APPDATA%\freescope\instruments.json`)
  - `def load_instruments(path: Path | None = None, *, strict: bool = False) -> list[InstrumentConfig]` → `[HANTEK, *configured]`. One validator for load and mutations: known addable model, port (after `normalize_port`) matches `^COM[1-9][0-9]{0,2}$`, id matches `[a-z0-9][a-z0-9-]{0,31}`, id ≠ `hantek`, ids unique, normalized ports unique. Missing file → `[HANTEK]`. Invalid file or entry: `strict=True` raises `ValueError` naming the file and entry; `strict=False` logs a warning and skips **the invalid entries only** (a duplicate port keeps the first entry).
  - `def add_instrument(model: str, port: str, *, id: str | None = None, path=None) -> InstrumentConfig` (default id = model id, then `model-2`, …), `def remove_instrument(id: str, path=None) -> None` (refuses `hantek`). Both: read-modify-write under an exclusive lock on `instruments.json.lock` (`msvcrt.locking`, retry up to 5 s), validated, written atomically (temp + `os.replace`).
  - File format: `{"format": 1, "instruments": [{"id": "fluke123", "model": "fluke123", "port": "COM6"}]}`

- [ ] **Step 1: Write the failing tests:** `test_missing_file_gives_only_hantek`, `test_add_list_remove_roundtrip`, `test_refuses_duplicate_port_unknown_model_reserved_id`, `test_refuses_invalid_port` (`""`, `"LPT1"`, `"COM0"`, `"/dev/ttyUSB0"`), `test_ports_normalized` (`com6` and `\\.\COM6` collide), `test_hantek_cannot_be_removed`, `test_registry_tolerates_bad_file` (garbage JSON → `[HANTEK]` + warning; `strict=True` → `ValueError` with the path; a file with one good and one duplicate-port entry keeps the good one), `test_concurrent_adds_both_kept` (two threads add different ports → both present), `test_relative_override_resolved` (env `FREESCOPE_INSTRUMENTS=reg.json` + chdir → `instruments_path()` is absolute), `test_start_service_passes_absolute_registry` (monkeypatched `subprocess.Popen` captures env), `test_models_describe_fluke_and_hantek`.
- [ ] **Step 2: Run** `python -m pytest tests/instruments -q` — FAIL. **Step 3: Implement** (no Qt or serial imports at module level). **Step 4: Run** — pass; full suite — pass.
- [ ] **Step 5: Commit** "Instruments: model descriptions and the instrument registry".

### Task 2: Fluke instrument slots in the service

**Files:**
- Create: `src/freescope/service/slots.py`
- Modify: `src/freescope/service/server.py`, `src/freescope/service/events.py` (per-subscriber protocol), `src/freescope/service/protocol.py` (`FlukeRejected` frame)
- Test: `tests/service/test_slots.py`

**Interfaces:**
- Consumes: Task 1; Plan 1 `SerialLink`, `fake_link`, `FakeFluke123Port`, `Reply`, `FlukeLink`.
- Produces:
  - `class InstrumentSlot`: `__init__(self, config, open_link: Callable[[InstrumentConfig], FlukeLink], changed: Callable[[], None])`; `broker: Broker` (its own, cleanup `self._cleanup`), `io: threading.RLock` (all meter I/O), `state_lock: threading.Lock` (guards `state`, `error`, `identity`, `retiring`, `idle_gen`), `state: "closed"|"open"|"error"`, `retiring: bool`; `def run(self, conn, fn: Callable[[FlukeLink], T]) -> T` — the slot's equivalent of `_usb_op`: implicit per-op acquire through the service's `_acquire` helper when not explicitly held, then under `io`: re-check `broker.check(c)` and `broker.holder is c` (else "lost the instrument lock"), open the link if needed (failure → `state="error"`, `error=str(e)`, `DsoError`), run `fn`, release an implicit lock afterwards; `def close(self) -> None` (under `io`); `def public(self) -> dict` (`id, model, port, state, error, identity, holder, since, waiting, retiring`; reads only `state_lock` fields and broker snapshots).
  - `Broker.try_reserve(c: ClientInfo) -> bool` (new, small): under the broker's lock, makes `c` the holder **only if there is no holder, no waiter and no hand-over cleanup running**, never queues, returns False otherwise. A reserved holder cannot be revoked: an `override` arriving during a reservation is queued at the head and granted when the reservation is released; its reply is then `{"ok": true, "revoked": null, "granted": true}`, the server counts it as an explicit hold (`conn.explicit += 1`) exactly like a revoking override, and `RemoteTransport.override()` sets its override-held state when `granted` is true even though nobody was revoked, so the GUI's normal `release()` lets go.
  - Idle close: when the broker has no holder and no waiter, arm a timer. On fire: `broker.try_reserve(internal)` (`ClientInfo(name="FreeScope service (closing port)", kind="client", …)`); if False, do nothing (the next free moment re-arms the timer). If True: take `io`, close the link (1200 baud), release `io`, update `state` under `state_lock`, publish, then release the reservation. Clients arriving meanwhile queue normally. No generation counters and no state reads under `io`.
  - `Broker.retire(reason: str)` (new, small): from then on `acquire`, queued hand-offs and `revoke` (override) raise `DsoError(reason)` for everyone except the current holder, whose own `release`/`bye` still work; current waiters are dropped with that error. Retiring is atomic under the broker's own lock, and `_finish_handover` re-checks it: an override that entered `revoke()` before retirement gets the removal error instead of the grant.
  - `ScopeService.__init__(..., instruments: list[InstrumentConfig] | None = None, open_fluke_link: Callable[[InstrumentConfig], FlukeLink] | None = None)`. The new server always speaks protocol 2 (with `instruments=None` it serves only the Hantek but still answers v2 requests).
  - `_Conn.slot: InstrumentSlot | None` (None = Hantek) and `_Conn.protocol: int`. One helper `_broker_of(conn)` used by **every** broker path: `hello`'s lifetime acquire, `_acquire`, `_watch`'s drop, `acquire`, `release`, `bye`/`_end_lock`, `ask_release`, `override`, `_disconnect`'s drop, and `stop()`.
  - `hello`: optional `protocol` (default 1) and `instrument` (default `"hantek"`; any value other than `"hantek"` requires `protocol: 2`); unknown or retiring id → `DsoError("no instrument named 'x' (configured: …)")` before any lock is taken. Protocol-2 replies add `"protocol": 2, "instruments": [ids], "instrument": id, "model": <the slot's configured model id, e.g. "fluke123">`.
  - `subscribe` with `"protocol": 2` gets v2 status events; without it, v1 events (Hantek-only roster). `EventHub.publish` takes a `make(sub) -> dict | None` per-subscriber builder (None = nothing for this subscriber). v1 subscribers get a status event only when `status_v1()` differs from the last one sent to them, and never a `preempted` or `release_request` event about a Fluke connection (today's anonymous-subscriber delivery of `preempted` applies to Hantek events only). Fluke `preempted`/`release_request` events go only to **v2** subscribers, including a v2 subscription naming the target client; `RemoteTransport.subscribe` sends the protocol its connection negotiated, so a Fluke client's own subscription is always v2.
  - `status_v1()` = today's dict with `clients` filtered to Hantek connections (used for v1 `status` op, v1 events, and `launch.fetch_status` default); `status_v2()` = `{"protocol": 2, **status_v1() fields, "clients": [every connection, each with "instrument"], "instruments": {"hantek": {usb, resource, holder, waiting}, "<id>": slot.public()}}`.
  - Fluke-connection ops (implicit per-op lock like `_usb_op`): `fluke_identity` → `{"identity"}`; `fluke_exchange` (`command` str only — it must match `^[A-Z]{2}( [ -~]*)?$`, one command, no CR/LF; `reply` name, `timeout_s` optional, `retry_rejected`; **refuses `PS`, `PC`, `RI` and `DS`** — those go through the dedicated ops; raw bytes are accepted only as `fluke_program_setup`'s payload, which must parse with Plan 1's `parse_setup`); `fluke_program_setup` (payload = raw block → `link.program_setup`); `fluke_settle_command` (`command` ∈ {`RI`, `DS`} → `link.settle_command`, Task 3); `fluke_resync`. Hantek ops (`write`, `write_raw`, `read_raw`, `query`) on a Fluke connection → `DsoError("not a Hantek connection")`, and Fluke ops on a Hantek connection likewise.
  - `FlukeRejected` crosses the wire as `{"ok": false, "error": "FlukeRejected", "message", "command", "ack", "error_word", "explanation"}`; `raise_for` rebuilds `FlukeRejected(command, ack, error_word, explanation)`.
  - A client that disconnects while its op runs: the service thread is inside the transaction and finishes it (Plan 1's link applies its own timeouts and aborts); the reply send then fails, `_disconnect` drops the client from the slot's broker, and the next holder is granted only after `io` is released. (No cancellation of a running transaction: it is bounded by the reply deadline.)
  - `_disconnect`: Hantek USB closes when the last Hantek connection leaves; the service idle timer arms when no connections at all remain.
  - Transaction admission: `InstrumentSlot.run()` admits an op under `state_lock` — refused with `DsoError("the FreeScope service is stopping")` if `slot.stopping` is set, otherwise counted in `slot.active_ops` (decremented when the op ends). `stop()` sets `stopping` on every slot under its `state_lock`, so the shutdown snapshot and admission are mutually exclusive: an op is either admitted before the snapshot (and listed as busy) or refused.
  - `stop()`: close every broker (Hantek and slots: no further grants) → set `stopping` on every slot and write `stopping.json` from `active_ops`/`state` → drop all clients → for each slot, wait for `io` **until the transaction in flight completes** (each is bounded by its own deadlines, at most 2 × 120 s + recovery) then `close()` (restores 1200) → then today's Hantek USB close → `_stopped.set()`. `freescope-service --stop` (a separate process): after the `shutdown` reply it waits for the service process (`Endpoint.pid`) to exit. The service, in `stop()` **right after closing every broker** (so no new slot operation can start after the snapshot) and again whenever a slot finishes, writes `stopping.json` (atomically) in its service directory listing the ports of slots still busy or open; if the process has not exited after 5 s, `--stop` reads that file and prints "waiting for the Fluke on COMx to finish…" for the ports listed.
  - Protocol-2 Fluke requests: when the service starts executing the op (after any queueing), it sends `{"started": true}` before the final reply, so the client knows when the execution deadline begins.

- [ ] **Step 1: Write the failing tests** (Hantek on `FakeTransport`; Fluke slot `open_link = lambda cfg: fake_link()` or a gated `FakeFluke123Port` whose reads block on a `threading.Event`; raw protocol client from `tests/service/conftest.py`):
  `test_v1_hello_status_and_events_unchanged` (v1 hello/status/subscribe byte-for-byte keys as today with a Fluke client also connected: `clients` lists only Hantek connections),
  `test_v2_status_lists_instruments`,
  `test_hello_unknown_instrument` and `test_non_hantek_requires_protocol_2`,
  `test_fluke_exchange_is`, `test_independent_locks`, `test_fluke_lock_queues_second_client`,
  `test_dead_queued_fluke_client_removed` (second client queued, its socket closed → `waiting` list empties, the holder's release grants nobody),
  `test_override_waits_for_running_io` (gated QW in progress; gui override replies only after the gate opens; the holder's op completes),
  `test_client_dies_during_exchange` (gated QP: assert the fake is mid-reply, close the client socket, open the gate; then: fake not `busy`, no transfer pending, slot lock free, a new client's `fluke_exchange IS` works),
  `test_exchange_refuses_ps_pc_ri_ds_and_malformed` (also `"IS\rPC 9600"`, lower case, `command_hex`),
  `test_v1_subscriber_gets_no_fluke_events` (a Fluke-only lock change and a Fluke override → a v1 subscriber receives nothing),
  `test_retired_broker_refuses_share_client_and_override` (holder finishes; an already-connected share client's `acquire` and a gui `override` get the removal error),
  `test_idle_close_yields_to_arriving_client` (a client acquiring while the timer holds the broker queues briefly, then finds the port reopened),
  `test_started_frame_sent_for_fluke_ops` (v2 only; v1 Hantek replies unchanged),
  `test_port_busy_is_reported_and_retried`,
  `test_idle_close_restores_1200`, `test_idle_timer_gives_up_when_slot_in_use` (timer fires while a client holds or waits → port stays open), `test_try_reserve_never_queues` (busy broker → False at once, no waiter added), `test_override_during_reservation_waits` (granted after the reservation ends, never revokes it; reply `granted: true`; the GUI client's `release()` then frees the slot), `test_try_reserve_refused_during_handover_cleanup`, `test_stop_writes_stopping_file_with_busy_ports` (a gated transaction started just before `stop()` is listed; a client **already holding** a closed slot that tries its first op after `stop()` began is refused and its port never opens), `test_override_racing_retire_gets_removal_error`, `test_targeted_fluke_events_need_v2_subscription`,
  `test_status_not_blocked_by_long_io` (`status` op answers within 0.5 s while a gated QP holds `io`),
  `test_hantek_usb_closes_when_last_hantek_client_leaves_even_with_fluke_client`,
  `test_stop_waits_for_fluke_io_and_restores_1200`,
  `test_rejection_crosses_the_wire` (all four fields).
- [ ] **Step 2: Run** `python -m pytest tests/service/test_slots.py -q` — FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `python -m pytest tests/service -q` — all pass, existing service tests unchanged.
- [ ] **Step 5: Commit** "Service: Fluke instrument slots with their own locks; protocol 2".

### Task 3: Client side — version probe, `ServiceFlukeLink`, `Fluke123.connect`

**Files:**
- Modify: `src/freescope/service/client.py` (`RemoteTransport.connect(..., instrument=None, protocol=1)`; request-scoped deadline), `src/freescope/service/launch.py` (`fetch_status(ep, timeout_s=1.0, *, protocol: int = 1)`)
- Create: `src/freescope/instruments/fluke/remote.py`
- Modify (extends Plan 1): `src/freescope/instruments/fluke/link.py` (`FlukeLink.settle_command(command: Literal["RI", "DS"]) -> None`, implemented by `SerialLink` as exchange + 2 s settle + `resync()` in one recovery boundary), `src/freescope/instruments/fluke/f123.py` (`reset()`/`default_setup()` call `settle_command`; `Fluke123.connect`; optional `hold()` around multi-command sequences)
- Test: `tests/service/test_fluke_client.py`

**Interfaces:**
- Consumes: Task 2 ops.
- Produces:
  - `RemoteTransport.hold(wait_s: float | None = None)`: passes `wait_s` to its `acquire` (the service's `acquire` op already takes `wait_s`); not granted in time → `ScopeBusy` with the holder. (Plan 3 relies on this.)
  - Cancellable connect: `ServiceFlukeLink.connect(..., cancel: threading.Event | None = None, on_socket: Callable[[socket.socket], None] | None = None)` and the same two parameters on `Fluke123.connect` and `launch.fetch_status`/`RemoteTransport.connect`: every socket opened during connect (service discovery, the protocol probe, `hello`) is passed to `on_socket` so an owner can close it from another thread; `cancel` is checked before each stage and before the lost-connection retry — once set, connect raises `DsoError("cancelled")` and never retries.
  - `RemoteTransport._request(..., deadline_s: float | None = None)`: when given, waiting stays unbounded (with `waiting` notices) until the service's `{"started": true}` frame; from that frame the final reply must arrive within `deadline_s`, else the client drops the connection with `ScopeTimeout` (the service still finishes the transaction — Task 2). Requests without `deadline_s` behave exactly as today.
  - `fetch_status(ep, timeout_s=1.0, *, protocol=1)` subscribes with that protocol (non-owning: it never takes a lock).
  - `class ServiceFlukeLink(FlukeLink)`: `@classmethod connect(cls, ep, instrument: str, *, name: str, kind: str = "client", share: bool = False, wait_s=None, on_wait=None) -> ServiceFlukeLink` — **first** `fetch_status(ep, protocol=2)`; if it is None (no service) raise `DsoError("lost connection…")`, if it lacks `protocol` ≥ 2 raise `DsoError("the running FreeScope service is older than this FreeScope; restart it (freescope-service --stop)")` — so an old service is never sent a Fluke `hello` and its Hantek lock is never taken; then `RemoteTransport.connect(..., instrument=instrument, protocol=2)` (a `share`/`gui` connection takes **no** lock at connect). Connecting never touches the meter: `ServiceFlukeLink.model` is the slot's configured model from the hello reply (the service only ever opens a port whose `ID` passed `SerialLink.open`'s check), and `identity` is fetched lazily via `fluke_identity` on first access, under the caller's lock if it holds one — so the first lock request a caller makes (e.g. `hold(wait_s=5)`, `ask_release`, `override`) is also its first broker request. `Fluke123.__init__` accepts a link that has `model == "fluke123"` without reading `identity` (Plan 1's identity check still applies to direct `SerialLink`s); `exchange`, `program_setup`, `settle_command`, `resync` send the Task 2 ops with the Global Constraints budgets; `exchange` accepts `str` commands only and raises `ValueError` locally for a `bytes` command (Plan 1 sends bytes only through `program_setup` once Plan 1 Task 7 uses it) or a string that fails the Task 2 pattern; `hold()` → the transport's `hold()`; `close()` → `bye`.
  - `Fluke123.connect(instrument: str = "fluke123", *, direct: bool = False, port: str | None = None, fake: bool = False, fake_mode: str = "scope", name: str | None = None, kind: str = "client", share: bool = False, wait_s=None, on_wait=None) -> Fluke123` — `fake` → Plan 1's local fake; `direct` → `Fluke123.open(port)`, refused with `ScopeBusy` when the service has that port's slot `open` (checked with `fetch_status(protocol=2)`); otherwise `launch.ensure_service()` then `ServiceFlukeLink.connect`, retrying once on "lost connection" like `Scope.open`.
  - `Fluke123` wraps only true multi-command sequences in `with self._hold():` (the link's `hold()` when it has one, else a null context): `capture` (IS + QW…), `readings` (several QM), `clock` (RD + RT), `sync_clock` (RD, RT, WD, WT). `trend`, `setup` are single exchanges; `save_setup` reads the block, then writes the file outside any hold.

- [ ] **Step 1: Write the failing tests:** `test_fluke123_through_service_matches_direct` (same fake data, `capture("AB")` equal), `test_old_service_refuses_instrument_cleanly` (a v1 stub service — a tiny socket server answering today's protocol-1 frames only — with its Hantek held by another stub client: `Fluke123.connect` raises the restart message within 2 s and the stub saw no `hello`), `test_flukerejected_reraised_with_all_fields`, `test_connect_takes_no_lock_and_reads_no_identity` (Fluke slot held by another client: `Fluke123.connect(..., share=True)` returns at once; the first `hold(wait_s=0.5)` raises `ScopeBusy` after ~0.5 s), `test_connect_cancel_at_each_stage` (a stalled probe and a stalled hello: setting `cancel` and closing the reported sockets ends connect with "cancelled" and no retry), `test_default_screen_survives_long_transfer` (real client, `timeout_ms=1000`, fake `QP` paced to 15 s → succeeds), `test_queued_then_stalled_op_times_out` (queued behind a holder for longer than its budget → still waits; once started, a gated op that never finishes → `ScopeTimeout` after the budget), `test_reset_settles_and_resyncs_in_service` (fake `reset_resets_baud=True`; the client socket is closed right after sending `fluke_settle_command`; a second client's `IS` afterwards works at the service's baud), `test_capture_sequence_not_interleaved` (two share connections; the first client's `capture("A")` is gated after `IS`; the second client's `readings()` blocks until the gate opens; fake `log` shows `IS`, `QW 11` adjacent), `test_direct_refused_while_service_holds_port`.
- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** **Step 4: Run** `python -m pytest tests/service tests/fluke -q` — pass.
- [ ] **Step 5: Commit** "Client: version probe, ServiceFlukeLink, Fluke123.connect; settle_command".

### Task 4: Service start-up, registry reload, tray, `--status`

**Files:**
- Modify: `src/freescope/service/app.py`, `src/freescope/service/server.py` (`reload_instruments`), `src/freescope/service/tray.py`
- Test: `tests/service/test_reload.py`, `tests/service/test_tray.py` (add), `tests/service/test_launch.py` (add)

**Interfaces:**
- Produces:
  - Start-up: real service → `load_instruments()`; `--fake` → the registry is ignored and the service serves exactly `hantek` (FakeTransport) and `fluke123` (simulated, `open_link = lambda cfg: fake_link()`); on a fake service `reload_instruments` is a no-op returning empty lists, so the two simulated instruments never change.
  - Op `reload_instruments` (any protocol-2 client) → `{"added": [...], "removed": [...], "replaced": [...]}`. Under `service._state` (so it is serialized with `hello` and `stop`): compute the new set; a removed or changed (same id, different port/model) slot is marked `retiring` at once and its broker `retire("instrument 'x' was removed")`d (Task 2): new `hello`s for it are refused, waiters dropped, later `acquire`s and overrides from already-connected clients refused, the current holder keeps its lock until it releases; when free, the slot closes (restoring 1200) and only then is a replacement with the same id or port created. A new port that is still reserved by a retiring slot waits for that close.
  - Tray: with only the Hantek configured, the tooltip and colours are exactly today's (`"Scope free"`, `"Scope not connected"`, `"In use by …"`). With Fluke slots: one line per instrument (`"Hantek DSO2D15: free"`, `"Fluke 123 (COM6): in use by pytest (PID 12)"`, `"Fluke 123 (COM7): error: <message>"`), icon colour = red if any instrument is in error, else amber if any is held, else green. The tray uses `status_v2()`.
  - `freescope-service --status` prints `status_v2()` JSON.

- [ ] **Step 1: Write the failing tests:** `test_fake_service_serves_exactly_hantek_and_fluke123` (via `FREESCOPE_SERVICE_EXTRA_ARGS`, with a registry file listing other ports → ignored; after `instruments add` + `reload_instruments` the set is unchanged), `test_reload_adds_slot`, `test_reload_retires_held_slot` (holder continues; queued client gets "was removed"; new hello refused; after release the port is closed at 1200), `test_reload_replaces_same_id` (COM6 → COM7 while held: no client is ever bound to the new slot before the old one closed; afterwards new hellos use COM7), `test_tray_hantek_only_unchanged`, `test_tray_mixed_states_and_red_precedence` (one held Fluke + one error Fluke → red, three lines).
- [ ] **Step 2–4:** Run — FAIL; implement; run `python -m pytest tests/service -q` — pass.
- [ ] **Step 5: Commit** "Service: instruments from the registry, live reload, tray per instrument".

### Task 5: CLI — `-i`, `status`, `instruments`, `fluke` through the service

**Files:**
- Modify: `src/freescope/cli.py`, `src/freescope/cli_fluke.py`
- Test: `tests/test_cli_instruments.py`

**Interfaces:**
- Produces:
  - Global `-i/--instrument NAME` (default `hantek`), resolved against the registry in the group callback (`ctx.obj["instrument"] = InstrumentConfig`). The `command` decorator dispatches **before** opening anything: for a non-Hantek instrument it calls the command's Fluke implementation (registered with `@fluke_variant(command_name)`) or exits 2 with `"<command> is not available on Fluke 123 (available: capture, measure, watch, fluke, log)"`. Hantek behaviour is untouched.
  - `_channel` callback: with a Fluke instrument it accepts `A|B|1|2|ch1|ch2` → `"A"`/`"B"`; with the Hantek it is unchanged (A/B rejected as today).
  - Fluke `capture`: `meter.capture("AB")` → `(Capture, settings)`. Only if it raises `FlukeRejected` for `QW 21`/`QW 20` **with ack 2** **and** `meter.reading("B.main")` is also rejected with ack 2 (the manual: B readings exist only while B is on — evidence that B is off), retry `capture("A")` and print `"B not captured: channel B is off"` (stderr). If B's reading works, the QW rejection had another cause and propagates; any other error (roll mode on A, malformed reply) propagates. `--npz`, `--plot` as today; `--csv` via Plan 1's `write_fluke_csv`; `--points`/`--wait` other than default → usage error.
  - Fluke `measure CHANNEL ITEMS…` with items `main, sub, max, avg, min, max_time, avg_time, min_time` → `{"A.main": v, …}` (`--json`) or `A main = 89.6 mV` lines (unit from Plan 1 Task 10 settings if known, else bare number). `--computed`/`--enable` → usage error. `watch` polls the same with `--every/--count`, output like today's `watch`.
  - `status`: `fetch_status(protocol=2)`; prints one line per instrument (`--json` → `{"instruments": {...}}`). No service → `"FreeScope service not running"`, exit 0. A v1 service (no `instruments`) → prints the Hantek line, or with `--json` `{"protocol": 1, "instruments": {"hantek": {"usb", "resource", "holder", "waiting"}}}` on stdout; the notice `"The running service is older: restart it to see other instruments."` goes to stderr; exit 0.
  - `instruments list` (`--json` → `[{"id","model","port","state"}]`, `state` from a running v2 service or `"unknown"`), `instruments add MODEL PORT [--id ID]` (`--json` → the new config), `instruments remove ID`, `instruments scan [--add]` (`--json` → `[{"model","port","identity"}]`). Only successful mutations (`add`, `remove`, `scan --add` with at least one addition) send `reload_instruments`; if the service cannot be told (old/not running), print `"Saved; the running service will use it after a restart."`.
  - `freescope-cli fluke …`: through the service by default; instrument = `-i` (must be a Fluke) or the only configured Fluke (none → usage error "no Fluke configured: freescope-cli instruments add fluke123 COMx"; several → usage error listing ids); `--direct --port COMx` keeps Plan 1's path; `--fake` unchanged.

- [ ] **Step 1: Write the failing tests** (`CliRunner`; fake service via `FREESCOPE_SERVICE_EXTRA_ARGS`; registry in `tmp_path` via `FREESCOPE_INSTRUMENTS`): `test_hantek_commands_unchanged_without_i`, `test_hantek_channel_still_rejects_a`, `test_i_fluke_capture_npz`, `test_i_fluke_capture_b_unavailable_falls_back_to_a` (fake rejects `QW 21` and `QM 21` with ack 2), `test_i_fluke_capture_b_rejected_for_other_reason_is_an_error` (fake rejects `QW 21` but answers `QM 21`; and fake rejects `QW 21` with ack 3 while `QM 21` gets ack 2 → error, no fallback), `test_i_fluke_capture_roll_mode_is_an_error`, `test_i_fluke_measure_json`, `test_i_fluke_watch_count`, `test_unsupported_command_lists_available`, `test_status_lists_instruments`, `test_status_with_v1_service` (v1 stub; text and `--json`, notice only on stderr), `test_instruments_json_outputs`, `test_list_and_scan_do_not_reload`, `test_add_remove_reload_service`, `test_fluke_group_uses_service_by_default` (gated in-process fake `QP`: while gated, `status_v2()` shows the CLI as the Fluke holder), `test_fluke_group_ambiguous_or_missing_instrument`.
- [ ] **Step 2–4:** Run — FAIL; implement; run `python -m pytest tests/test_cli*.py tests/fluke -q` — pass.
- [ ] **Step 5: Commit** "CLI: -i, status, instruments; fluke group through the service".

### Task 6: Instrument scan

**Files:**
- Modify: `src/freescope/instruments/registry.py`, `src/freescope/instruments/fluke/link.py` (adds `SerialLink.identify_only(timeout_s: float) -> str | None`)
- Test: `tests/instruments/test_scan.py`

**Interfaces:**
- Produces:
  - `SerialLink.identify_only(timeout_s)`: open the port at 1200, ESC + drain + `ID` with `timeout_s`; if silent, the same at 19200; returns the ID text or None; **never sends `PC`** or anything else; always closes the handle (`finally`), leaving the meter at whatever baud it was.
  - `@dataclass(frozen=True) class Found: model: str; port: str; identity: str` and `def scan(*, list_ports: Callable[[], list[str]] | None = None, open_port=None, timeout_s: float = 1.5) -> list[Found]` — ports from `serial.tools.list_ports.comports()` (`.device`, normalized); skipped: every port in the registry **and** every port the running service reports as reserved (new `status_v2()` field `"reserved_ports"`: the ports of all slots, including retiring ones until they have closed); and the scan **holds the registry lock** (`instruments.json.lock`, Task 1) for its whole run, while `add_instrument`/`remove_instrument` take the same lock, and the service's `reload_instruments` holds it **from reading the registry until its new slots are published** (lock order: registry lock → `service._state`; the `status` op used by the scan to read `reserved_ports` takes neither) — so no slot can be created for a port during the scan, and the service only ever opens configured or still-reserved ports: the scan never races a slot; each remaining port is probed with `identify_only`; `FLUKE 123` → `fluke123`; other replies ignored; errors and silence are logged and skipped.

- [ ] **Step 1: Write the failing tests:** `test_scan_finds_fake_fluke` (one `FakeFluke123Port`, one silent port), `test_scan_skips_configured_ports`, `test_scan_skips_retiring_slot_port` (port removed from the registry but its slot still retiring in the service → skipped), `test_add_waits_for_running_scan` (an `add_instrument` started during a scan returns only after the scan released the registry lock), `test_reload_holds_registry_lock_until_published` (a remove + scan started while a reload is between reading and publishing waits; the scan then sees the port as reserved), `test_identify_only_never_sends_pc_and_closes` (fake `log` holds only ESC/`ID`; `is_open` False; also when `ID` raises).
- [ ] **Step 2–4:** Run — FAIL; implement; run — pass.
- [ ] **Step 5: Commit** "Instruments: scan COM ports for Fluke meters".

### Task 7: pytest `instrument()` fixture, hardware check, docs

**Files:**
- Modify: `src/freescope/pytest_plugin.py`, `README.md` (multi-instrument section), `docs/hardware-notes.md`
- Create: `tests/hardware/test_service_fluke_hw.py`
- Test: `tests/test_pytest_plugin.py` (add)

**Interfaces:**
- Produces: fixture `instrument` (function scope) returning `factory(id: str) -> Fluke123 | Scope`. `"hantek"` → `request.getfixturevalue("scope")` (resolved **only** when asked, so Fluke-only tests never open the Hantek). A Fluke id → a session-cached `Fluke123.connect(id, fake=--freescope-fake, name="pytest", wait_s=--freescope-wait-scope, on_wait=_waiting_notice(config))`, closed at session end. `Preempted` from a Fluke ends the run the way the Hantek's does today (same hooks).

- [ ] **Step 1: Write the failing tests** (pytester, **through a simulated service** — `FREESCOPE_SERVICE_EXTRA_ARGS="--fake --no-tray --idle-minutes 1"`, no `--freescope-fake`): `test_instrument_fixture_through_service` (a test calling `instrument("fluke123").readings()` passes), `test_fluke_only_run_leaves_hantek_free` (during the test, `status_v2()["instruments"]["hantek"]["holder"]` is None), `test_override_ends_run` (a gui client overrides the Fluke mid-test → the run stops like a Hantek override).
- [ ] **Step 2–4:** Run — FAIL; implement; run — pass.
- [ ] **Step 5: Hardware test** (`hardware`, owner's bench): `test_hw_two_instruments_at_once` — through the real service, the Hantek session sets the generator (preserved) while a second connection captures Fluke A; FFT peak at the generator frequency; `status_v2()` shows both holders at once. Run after `freescope-cli instruments add fluke123 COM6`: `$env:FREESCOPE_FLUKE_PORT="COM6"; python -m pytest -m hardware tests/hardware/test_service_fluke_hw.py -v` — pass.
- [ ] **Step 6: Docs, full suite, ruff** — `python -m pytest -q`; `python -m ruff check src tests` — pass.
- [ ] **Step 7: Commit** "pytest instrument() fixture; multi-instrument docs; bench check".
