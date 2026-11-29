# Multi-instrument Service (Plan 2 of 5) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The FreeScope service shares every configured instrument (the Hantek plus Fluke 123s), each with its own lock, so the CLI, pytest, scripts and (in Plan 3) the GUI can use several instruments at once; the CLI gains `-i`, `status` and `instruments`; pytest gains an `instrument()` fixture.

**Architecture:** The Hantek path of `ScopeService` stays as it is (A1). Each configured Fluke becomes an `InstrumentSlot` with its own `Broker`, mutex and `SerialLink`; a connection names its instrument at `hello` and every op on that connection goes to that slot. A Fluke op is one whole `FlukeLink` transaction run inside the service (`fluke_exchange`, `fluke_program_setup`, `fluke_resync`), so a client that dies mid-transfer can never strand the meter. Client side, `ServiceFlukeLink` implements Plan 1's `FlukeLink` over the existing request/reply socket, so `Fluke123` is unchanged.

**Tech Stack:** Python 3.10, the existing loopback TCP service protocol, pyserial (Fluke slots only), click, pytest.

**Spec:** `docs/superpowers/specs/2026-11-29-multi-instrument-design.md` (sections 5.1, 5.2, 5.4, 5.8, 6). **Depends on:** Plan 1 (`docs/superpowers/plans/2026-11-29-fluke-123-driver.md`) — `FlukeLink`, `Reply`, `SerialLink`, `fake_link`, `Fluke123`.

## Global Constraints

- A1: a client that sends no `instrument` and no `protocol` in `hello` gets exactly today's behaviour; today's `status` fields (`usb`, `resource`, `holder`, `waiting`, `clients`) keep their meaning (the Hantek's). All existing tests under `tests/` pass unchanged after every task.
- The Hantek `TransferGuard`, `_usb_op`, `_open_usb`, `_close_usb`, `_cleanup` code paths are not restructured; new code sits beside them.
- One connection = one instrument. A program using two instruments opens two connections.
- Protocol version: `PROTOCOL = 2`. `hello` replies carry `"protocol": 2` and `"instruments": [ids]`.
- Instrument ids: `"hantek"` is always present (model `dso2d15`, today's resource rules). Configured ids come from `%APPDATA%\freescope\instruments.json` (env override `FREESCOPE_INSTRUMENTS`).
- A Fluke slot opens its COM port on the first op and closes it (`PC 1200` first, via `SerialLink.close`) after `FLUKE_IDLE_CLOSE_S = 30.0` seconds with no holder, and on service stop.
- Fluke exchanges can take 60 s (screens): the client raises its request timeout to `exchange timeout + 10 s` for each Fluke op.
- Only `kind == "gui"` clients may `override` (as today), per instrument.
- Commit identity: `git -c user.name="Patrick Murray" -c user.email=scope-desk@example.invalid commit …`; trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **Old service, new client** (service started before an upgrade): asking it for a Fluke must fail with "the running FreeScope service is older than this FreeScope; restart it" and must not leave the client holding the Hantek (Task 3 `test_old_service_refuses_instrument_cleanly`).
2. **Client killed mid Fluke op** (Ctrl-C, crash): the op still finishes or aborts inside the service, the slot's lock is freed and the next client finds the meter at the transfer baud and idle (Task 2 `test_client_dies_during_exchange`).
3. **Unknown or removed instrument id** at `hello`, and a registry file that is missing, empty or malformed: clear error naming the id or the file; the service still serves the Hantek (Task 1 `test_registry_tolerates_bad_file`, Task 2 `test_hello_unknown_instrument`).
4. **COM6 taken by another program** (FlukeView, the Plan 1 `--direct` path): the slot reports state `"error"` with the OS message, does not crash, and retries on the next op (Task 2 `test_port_busy_is_reported_and_retried`).
5. **Two programs on two instruments at once**: pytest holds the Hantek while a CLI uses the Fluke; neither waits for the other (Task 2 `test_independent_locks`).

---

### Task 1: Model descriptions and the instrument registry

**Files:**
- Create: `src/freescope/instruments/models.py`, `src/freescope/instruments/registry.py`
- Test: `tests/instruments/test_registry.py` (create `tests/instruments/__init__.py`)

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class ModelDescription: id: str; display_name: str; connection: Literal["usb", "serial"]; channels: tuple[str, ...]; captures: frozenset[str]; readings: tuple[str, ...]; actions: frozenset[str]; has_generator: bool; decodable_setup: bool; addable: bool`
  - `MODELS: dict[str, ModelDescription]` with `"dso2d15"` (`"Hantek DSO2D15"`, usb, channels `("CH1", "CH2")`, captures `{"normal"}`, readings = the Hantek measurement item names from `freescope.scope`, actions `{"capture", "measure", "watch", "generator"}`, has_generator True, decodable_setup False, addable False — it is always present) and `"fluke123"` (`"Fluke 123"`, serial, `("A", "B")`, `{"normal", "minmax", "trend"}`, `tuple(Fluke123.READING_FIELDS)`, `{"capture", "measure", "watch", "trend", "screen", "setup", "auto", "default", "arm", "trigger", "clock", "keypad", "power", "reset", "clear-memory"}`, False, True, True).
  - `@dataclass(frozen=True) class InstrumentConfig: id: str; model: str; port: str | None`
  - `HANTEK = InstrumentConfig("hantek", "dso2d15", None)`
  - `def instruments_path() -> Path`; `def load_instruments(path: Path | None = None) -> list[InstrumentConfig]` (always `[HANTEK, *configured]`; a missing file → only HANTEK; malformed JSON or entries → `ValueError` naming the file and entry, raised by `load_instruments(strict=True)`, logged and skipped with `strict=False`, the default)
  - `def save_instruments(items: list[InstrumentConfig], path: Path | None = None) -> None` (atomic: temp file + `os.replace`; never writes HANTEK)
  - `def add_instrument(model: str, port: str, *, id: str | None = None, path=None) -> InstrumentConfig` (id defaults to the model id, then `model-2`, `model-3`…; refuses an unknown or non-addable model, a duplicate port, a duplicate id)
  - `def remove_instrument(id: str, path=None) -> None` (refuses `"hantek"`)
  - File format: `{"format": 1, "instruments": [{"id": "fluke123", "model": "fluke123", "port": "COM6"}]}`

- [ ] **Step 1: Write the failing tests:** `test_missing_file_gives_only_hantek`, `test_add_list_remove_roundtrip` (add fluke123 COM6 → id `fluke123`; second on COM7 → `fluke123-2`; remove → gone), `test_refuses_duplicate_port_and_unknown_model`, `test_hantek_cannot_be_removed`, `test_registry_tolerates_bad_file` (garbage JSON → `[HANTEK]` and a logged warning; `strict=True` → `ValueError` containing the path), `test_models_describe_fluke_and_hantek` (`MODELS["fluke123"].channels == ("A", "B")`, `"trend" in captures`, readings equal `Fluke123.READING_FIELDS` keys).
- [ ] **Step 2: Run** `python -m pytest tests/instruments -q` — FAIL (import).
- [ ] **Step 3: Implement** the two modules (no Qt, no serial imports at module level).
- [ ] **Step 4: Run** — pass; full suite — pass.
- [ ] **Step 5: Commit** "Instruments: model descriptions and the instrument registry".

### Task 2: Fluke instrument slots in the service

**Files:**
- Create: `src/freescope/service/slots.py`
- Modify: `src/freescope/service/server.py` (constructor, `_op_hello`, op dispatch, `status`, `stop`, `_disconnect`; new ops)
- Test: `tests/service/test_slots.py`

**Interfaces:**
- Consumes: Task 1 registry; Plan 1 `SerialLink`, `fake_link`, `Reply`, `FlukeLink`.
- Produces:
  - `class InstrumentSlot:` `__init__(self, config: InstrumentConfig, open_link: Callable[[InstrumentConfig], FlukeLink], changed: Callable[[], None])`; attributes `config`, `broker: Broker` (its own; cleanup = `self._cleanup`), `mutex: threading.RLock`, `state: Literal["closed", "open", "error"]`, `error: str | None`, `identity: str | None`; `def run(self, fn: Callable[[FlukeLink], T]) -> T` (under `mutex`: open the link if needed — on failure `state="error"`, `error=str(e)`, re-raise as `DsoError`; run `fn`; any exception leaves the link usable or closes it if `SerialLink` reported the port lost); `def close(self) -> None`; `def public(self) -> dict` → `{"id", "model", "port", "state", "error", "identity", "holder", "since", "waiting"}`; idle close timer (`FLUKE_IDLE_CLOSE_S`) armed when the broker becomes free, cancelled on acquire.
  - `ScopeService.__init__(..., instruments: list[InstrumentConfig] | None = None, open_fluke_link: Callable[[InstrumentConfig], FlukeLink] | None = None)` — one `InstrumentSlot` per non-Hantek config. `None` keeps today's single-instrument service.
  - `hello`: optional `instrument` (default `"hantek"`) and `protocol`; unknown id → `DsoError("no instrument named 'x' (configured: hantek, fluke123)")`; reply adds `"protocol": 2, "instruments": [...]`. `_Conn.slot: InstrumentSlot | None` (None = Hantek).
  - `acquire`, `release`, `bye`, `ask_release`, `override`, `activity` use `conn.slot.broker` when `conn.slot` is set (one small `_broker_of(conn)` helper; the Hantek branch is the existing code). `write`, `write_raw`, `read_raw`, `query` on a Fluke connection → `DsoError("not a Hantek connection")`.
  - New ops (Fluke connections only; implicit per-op lock exactly like `_usb_op` when not explicitly held): `fluke_exchange` (header `command` str or `command_hex`, `reply` = `Reply` name, `timeout_s`, `retry_rejected`; reply payload = the exchange's bytes), `fluke_program_setup` (payload = raw block), `fluke_resync`, `fluke_identity` (→ `{"identity": …}`, opens the link if needed). `FlukeRejected` crosses the wire with `ack`, `error_word`, `explanation` and is re-raised as `FlukeRejected` by the client (Task 3) — extend `protocol.error_header`/`raise_for` for it.
  - `status()` adds `"protocol": 2` and `"instruments": {"hantek": {…today's Hantek fields…}, "<id>": slot.public()}`; top-level fields unchanged.
  - Service stop closes every slot (restoring 1200 baud); a slot's broker is closed like the Hantek's.

- [ ] **Step 1: Write the failing tests** (service on `FakeTransport` for the Hantek plus a Fluke slot whose `open_link` is `lambda cfg: fake_link()`; raw protocol client from `tests/service/conftest.py`): `test_hello_fluke_and_exchange` (`fluke_exchange` `IS` → digits), `test_hello_unknown_instrument`, `test_independent_locks` (client A holds the Hantek via `acquire`, client B on the Fluke `acquire`s at once — no `waiting`), `test_fluke_lock_queues_second_client` (two Fluke clients: second gets `waiting` until the first releases), `test_client_dies_during_exchange` (fake paced `QP`; close the socket mid-op; afterwards a new client's `fluke_exchange IS` works, `slot.state == "open"`, fake `busy` False), `test_port_busy_is_reported_and_retried` (`open_link` raises `OSError("access denied")` once → error reply, `status()["instruments"]["fluke123"]["state"] == "error"`; next op opens), `test_idle_close_restores_1200` (`FLUKE_IDLE_CLOSE_S` patched to 0.1 → after release the fake port is closed at 1200), `test_status_keeps_old_fields_and_adds_instruments`, `test_hantek_ops_refused_on_fluke_connection`, `test_rejection_crosses_the_wire` (fake roll mode, `QW 11` → error reply with `ack == 2` and the explanation), `test_override_per_instrument` (a gui client overrides the Fluke holder; the Hantek holder is untouched).
- [ ] **Step 2: Run** `python -m pytest tests/service/test_slots.py -q` — FAIL.
- [ ] **Step 3: Implement** `slots.py` and the server changes.
- [ ] **Step 4: Run** `python -m pytest tests/service -q` — all pass, existing service tests unchanged.
- [ ] **Step 5: Commit** "Service: Fluke instrument slots with their own locks".

### Task 3: Client side — protocol check and `ServiceFlukeLink`

**Files:**
- Modify: `src/freescope/service/client.py` (`RemoteTransport.connect(..., instrument: str | None = None)`; sends `protocol: 2` when `instrument` is given; checks the reply)
- Create: `src/freescope/instruments/fluke/remote.py`
- Modify: `src/freescope/instruments/fluke/f123.py` (`Fluke123.connect`)
- Test: `tests/service/test_fluke_client.py`

**Interfaces:**
- Consumes: Task 2 ops; Plan 1 `FlukeLink`, `Reply`, `Fluke123`.
- Produces:
  - `RemoteTransport.connect(ep, *, …, instrument: str | None = None)`: when `instrument` is not None and the hello reply has no `protocol` ≥ 2, send `bye` and raise `DsoError("the running FreeScope service is older than this FreeScope; restart it (freescope-service --stop)")`.
  - `class ServiceFlukeLink(FlukeLink):` `@classmethod connect(cls, ep: Endpoint, instrument: str, *, name: str, kind: str = "client", share: bool = False, wait_s: float | None = None, on_wait=None) -> ServiceFlukeLink`; `identity` (from `fluke_identity`); `exchange`, `program_setup`, `resync` send the Task 2 ops (raising the request timeout to `timeout_s + 10` s; `bytes` commands as `command_hex`); `close()` → `bye`; `hold()` passes through to the transport (explicit acquire for multi-command sequences such as a capture's `IS` + `QW`).
  - `Fluke123.connect(instrument: str = "fluke123", *, direct: bool = False, port: str | None = None, fake: bool = False, fake_mode: str = "scope", name: str | None = None, kind: str = "client", wait_s: float | None = None, on_wait=None) -> Fluke123` — `fake` → Plan 1 fake; `direct` → `Fluke123.open(port)` (refused with `ScopeBusy` if the service holds that port open, like `Scope.open(direct=True)`); otherwise `launch.ensure_service()` then `ServiceFlukeLink.connect`, with the same one-retry-on-lost-connection as `Scope.open`.
  - `Fluke123` methods that send more than one command for one result (`capture`, `trend`, `readings`, `setup`+`save_setup`, `sync_clock`, `clock`) wrap the sequence in `self._link.hold()` when the link has one (SerialLink: a no-op context manager), so no other client interleaves between `IS` and `QW`.

- [ ] **Step 1: Write the failing tests:** `test_fluke123_through_service_matches_direct` (same fake data: `capture("AB")` through the service equals direct `fake_link` capture), `test_old_service_refuses_instrument_cleanly` (a service started with `instruments=None` — today's behaviour — has no `protocol`: `Fluke123.connect` raises the restart message; `status()["holder"]` is None afterwards), `test_flukerejected_reraised_on_client`, `test_capture_sequence_not_interleaved` (two threads: one `capture("A")`, one `readings()`; fake `log` shows `IS`, `QW 11` adjacent), `test_direct_refused_while_service_holds_port`.
- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** **Step 4: Run** `python -m pytest tests/service tests/fluke -q` — pass.
- [ ] **Step 5: Commit** "Client: protocol check, ServiceFlukeLink, Fluke123.connect".

### Task 4: Service start-up, `--fake`, tray and `--status`

**Files:**
- Modify: `src/freescope/service/app.py`, `src/freescope/service/tray.py`
- Test: `tests/service/test_tray.py` (add), `tests/service/test_launch.py` (add)

**Interfaces:**
- Consumes: Tasks 1–3.
- Produces: the service loads `load_instruments()` at start; `--fake` adds a simulated `fluke123` slot (`open_link = lambda cfg: fake_link()`) whatever the registry says; new op `reload_instruments` (any client) re-reads the registry, adds new slots, and closes removed slots once they are free (a held slot is removed when released); the tray tooltip lists one line per instrument (`"Hantek DSO2D15: free"`, `"Fluke 123 (COM6): in use by pytest (PID 12)"`, `"… error: <message>"`); the icon colour is the worst state (red if any error, amber if any held, else green); `freescope-service --status` prints the JSON including `instruments`.

- [ ] **Step 1: Write the failing tests:** `test_tray_lists_instruments_and_worst_colour` (Qt offscreen; fake service with a held Fluke → amber, tooltip contains both lines), `test_reload_adds_and_removes_slots`, `test_fake_service_has_fluke123` (start via `FREESCOPE_SERVICE_EXTRA_ARGS="--fake --no-tray --idle-minutes 1"`, `status()["instruments"]` contains `fluke123`).
- [ ] **Step 2–4:** Run — FAIL; implement; run `python -m pytest tests/service -q` — pass.
- [ ] **Step 5: Commit** "Service: instruments from the registry, simulated Fluke, tray per instrument".

### Task 5: CLI — `-i`, `status`, `instruments`, `fluke` through the service

**Files:**
- Modify: `src/freescope/cli.py` (global `--instrument/-i`; `capture`, `measure`, `watch` branches; new `status`, `instruments` group), `src/freescope/cli_fluke.py` (default through the service)
- Test: `tests/test_cli_instruments.py`

**Interfaces:**
- Consumes: Tasks 1–4; Plan 1 `cli_fluke`, `write_fluke_csv`.
- Produces:
  - Global `-i/--instrument NAME` (default: `hantek`). For a model whose `actions` lack the command: exit 2, `"<command> is not available on Fluke 123 (available: capture, measure, watch, …)"`.
  - Fluke branches: `capture` → `Fluke123.capture("AB")` (only the channels the meter returns), `--csv` via `write_fluke_csv`, `--npz`, `--plot` as today; `--points` other than default → usage error. `measure CHANNEL ITEMS…` → channel `1|2|A|B|ch1|ch2`, items from `main, sub, max, avg, min, max_time, avg_time, min_time` → readings `A.main` …; `--computed`/`--enable` → usage error. `watch CHANNEL ITEMS…` → the same readings polled with `--every/--count`, JSON lines as today.
  - `status` → one line per instrument from the service (`fetch_status`), `--json` the raw `instruments` dict; no service running → "FreeScope service not running" exit 0.
  - `instruments list` (id, model, port, state), `instruments add MODEL PORT [--id ID]`, `instruments remove ID`, `instruments scan [--add]` (Task 6), each calling `reload_instruments` when a service is running.
  - `freescope-cli fluke …`: through the service by default, instrument = `-i` (must be a Fluke) or the only configured Fluke (none or several → usage error listing them); `--direct --port COMx` keeps Plan 1's direct path; `--fake` unchanged.

- [ ] **Step 1: Write the failing tests** (`CliRunner`, fake service via `FREESCOPE_SERVICE_EXTRA_ARGS`, registry in `tmp_path` via `FREESCOPE_INSTRUMENTS`): `test_hantek_commands_unchanged_without_i` (existing `capture --npz` output identical), `test_i_fluke_capture_npz`, `test_i_fluke_measure_json` (`measure A main sub --json` → `{"A.main": …, "A.sub": …}`), `test_i_fluke_watch_count`, `test_unsupported_command_lists_available` (`-i fluke123 gen sine …` → exit 2 with the list), `test_status_lists_instruments`, `test_instruments_add_remove_reloads_service`, `test_fluke_group_uses_service_by_default` (fake service `status` shows the CLI as holder during a paced `screen`), `test_fluke_group_ambiguous_instrument`.
- [ ] **Step 2–4:** Run — FAIL; implement; run `python -m pytest tests/test_cli*.py tests/fluke -q` — pass.
- [ ] **Step 5: Commit** "CLI: -i, status, instruments; fluke group through the service".

### Task 6: Instrument scan

**Files:**
- Modify: `src/freescope/instruments/registry.py`, `src/freescope/instruments/fluke/link.py` (adds `SerialLink.identify_only() -> str | None`)
- Test: `tests/instruments/test_scan.py`

**Interfaces:**
- Produces: `@dataclass(frozen=True) class Found: model: str; port: str; identity: str` and `def scan(*, skip_ports: Iterable[str] = (), list_ports: Callable[[], list[str]] | None = None, open_port: Callable | None = None, timeout_s: float = 1.5) -> list[Found]` — lists COM ports (`serial.tools.list_ports.comports()` by default), skips `skip_ports` (the ports the service holds open, from `status()["instruments"]`), opens each remaining port with `SerialLink(port, open_port=…)` limited to `ID` (no `PC` — `SerialLink.identify_only()`, a small Plan 1 addition: ESC + `ID` at 1200 then 19200, nothing else), maps `FLUKE 123` → `fluke123`; other answers are ignored. USB: the Hantek is not scanned (always present). A port that errors or stays silent is skipped and logged, never raised.

- [ ] **Step 1: Write the failing tests:** `test_scan_finds_fake_fluke` (two fake ports: one `FakeFluke123Port`, one silent), `test_scan_skips_held_ports`, `test_scan_never_sends_pc` (fake `log` has only ESC/ID).
- [ ] **Step 2–4:** Run — FAIL; implement (`identify_only` on `SerialLink` + scan); run — pass.
- [ ] **Step 5: Commit** "Instruments: scan COM ports for Fluke meters".

### Task 7: pytest `instrument()` fixture, hardware check, docs

**Files:**
- Modify: `src/freescope/pytest_plugin.py`, `README.md` (multi-instrument section: registry, `-i`, `status`, `instruments`), `docs/hardware-notes.md`
- Create: `tests/hardware/test_service_fluke_hw.py`
- Test: `tests/test_pytest_plugin.py` (add)

**Interfaces:**
- Produces: fixture `instrument` (function scope) returning a factory `instrument(id: str) -> Fluke123 | Scope`: `"hantek"` returns the existing `freescope_session` scope; a Fluke id returns a session-cached `Fluke123.connect(id, fake=--freescope-fake, name="pytest", wait_s=--freescope-wait-scope)`, closed at session end. Preempted on a Fluke ends the run like the Hantek does today.

- [ ] **Step 1: Write the failing test** `test_instrument_fixture_fake` (pytester: a test using `instrument("fluke123").readings()` passes with `--freescope-fake`).
- [ ] **Step 2–4:** Run — FAIL; implement; run — pass.
- [ ] **Step 5: Hardware test** (`hardware`, owner's bench): `test_hw_two_instruments_at_once` — through the real service, pytest's Hantek session sets the generator (preserved) while a second connection captures Fluke A; the FFT peak matches the generator frequency; both locks are held at once (status shows two holders). Run `$env:FREESCOPE_FLUKE_PORT="COM6"; python -m pytest -m hardware tests/hardware/test_service_fluke_hw.py -v` after `freescope-cli instruments add fluke123 COM6`. Expected: pass.
- [ ] **Step 6: Docs, full suite, ruff.** `python -m pytest -q`; `python -m ruff check src tests` — pass.
- [ ] **Step 7: Commit** "pytest instrument() fixture; multi-instrument docs; bench check".
