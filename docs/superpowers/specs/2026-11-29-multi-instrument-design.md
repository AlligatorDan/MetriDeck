# Multi-instrument FreeScope: Fluke 123 now, Fluke 190 later

Status: design, builder-checked, awaiting the owner's approval (2026-11-29). Branch with the ported Fluke 123 capture: `feat/fluke-123`.

## 1. Intent

FreeScope today drives one instrument, the Hantek DSO2D15, very thoroughly: a shared background service,
a CLI, a pytest plugin, and a GUI with Capture / Analyse / Report / Library. The owner also has a
Fluke 123 ScopeMeter on COM6 and wants it to be a first-class instrument: **every control and every kind
of logging the 123 offers remotely should be reachable from both the CLI and the GUI, just like the
Hantek**. A Fluke 190 may follow later (no hardware yet), so adding a model must be cheap.

The owner's bench uses instruments together: the Hantek's generator drives Fluke Channel A, and
Fluke Channel B is on the Hantek's 5 V / 1 kHz probe-compensation reference. Several instruments
therefore have to be connected and usable at the same time.

## 2. Goals, non-goals, anti-goals

Goals
- G1. Several instruments connected at once; any program (GUI, CLI, pytest, scripts) can use any of
  them, shared through the one FreeScope service exactly as the Hantek is shared today (queueing,
  tray, ask-to-release, GUI override).
- G2. A model selector: add an instrument by model + port, with a Scan that finds instruments by asking
  them to identify themselves. Instruments are remembered and reconnect on demand.
- G3. Fluke 123 parity, CLI and GUI, for everything in its documented remote interface (section 5).
- G4. The 123's current settings are shown in FreeScope, decoded from its setup block (read-only).
- G5. Flexible, configurable logging across instruments, written as plain CSV that opens in Excel or
  pandas; plus download of the 123's own TrendPlot recording.
- G6. "Capture all": one click captures every connected instrument into a group of Library records.
- G7. Adding the Fluke 190 later is mostly a model description plus its differences.

Non-goals (this project)
- Changing individual 123 settings (V/div, timebase, trigger…) from FreeScope. The 123 has no command
  for it; doing it means editing and sending back the undocumented setup block. That is a separate,
  later experiment once decoding (G4) is reliable.
- Log analysis inside FreeScope (trend plots of logs, statistics on logs). Later.
- Fluke 190 hardware support beyond what can be built and tested against a simulator.
- Time-aligning captures from different instruments (they share no trigger).

Anti-goals (failure even if it "works")
- A1. Breaking anything the Hantek does today, or changing existing Hantek CLI commands, pytest
  fixtures, or saved-capture formats in an incompatible way.
- A2. Ever sending the 123 a setup block FreeScope modified. The manual warns it can crash the meter
  and need a reset. Only blocks returned verbatim by the meter may be sent back.
- A3. Two programs talking to COM6 at once, or a crashed client leaving the meter at 19200 baud or
  mid-transfer.
- A4. Logs that are hard to get data out of (proprietary formats, data only inside FreeScope).
- A5. Presenting a grouped "Capture all" as if the instruments were sampled at the same instant.

## 3. Constraints and facts

Environment: Windows 11, Python 3.10, PySide6, pyserial 3.5 (`freescope[fluke]` extra). Repository:
the FreeScope repo (package `freescope`). The service, endpoint and config live under
`%LOCALAPPDATA%\freescope\service`, `%APPDATA%\freescope`, `Documents\FreeScope`.

Fluke 123 (firmware V02.04), verified on the owner's meter on 2026-11-29 unless noted. Source:
"Remote control and programming reference for the Fluke 123", https://assets.fluke.com/manuals/123_____rmeng0000.pdf
- Optical serial cable, appears as a COM port (COM6 here). 8N1. Power-on 1200 baud; `PC 19200` for
  transfers. A meter left at 19200 by an interrupted session answers only at 19200 (handled today).
- Every command is two letters + optional parameters + CR. Every command gets an acknowledge digit + CR:
  0 ok, 1 syntax error, 2 execution error, 3 synchronisation error, 4 communication error. Ack 1 also
  covers "instruction not valid in present state" (ST bit 3): seen once for `QW 11`, probably with the
  meter in a non-scope state. After a non-zero ack, `ST` returns the error word; the message shown to
  the user must come from it (Appendix B: bits 0–6, 9, 14).
- Commands: AS auto set; AT arm (single shot); TA force trigger; CM clear all memories; CV interface
  version; DS default setup; GD power off / SO power on (adapter only); GL / GR keypad local / remote
  (F4 stays live); ID; IS status bits (Charging, AutoRanging, Remote, Battery, Adapter, Calibration
  necessary, Ground error, Triggered, Instrument on…); PC baud; PS program setup (a verbatim QS block,
  then wait ≥ 2 s); SS / RS take registers 1–10; QS query setup; SS / RS save / recall setup register; QM
  readings; QP screen dump (0 Epson FX, 1 LaserJet, 2 DeskJet, 3 PostScript); QW waveforms; RD / RT
  read clock date / time; WD / WT write them; RI reset (wait 2 s); ST error word.
- QM fields: 11/21 main reading A/B, 12/22 sub reading, 13/23 max, 14/24 average, 15/25 min,
  16/26, 17/27, 18/28 timestamps of max/avg/min. 13–18 and 23–28 return ack 2 unless TrendPlot is on
  (verified). Only displayed readings are available. Reply format `[sign]digits"E"sign digits`;
  `9.9E+37` means no reading (seen on QM 22).
- TrendPlot timestamps (QM 16 etc.) are seconds since midnight on the meter's clock (verified:
  4015 s ≈ the 01:06:55 clock stamp). **The owner's meter clock reads 1995-01-01**, so clock sync is
  needed before timestamps mean anything.
- QW 10 / 20 = min/max trace A / B, 11 / 21 = normal trace A / B; `,S` admin only, `,V` samples only.
  Admin block (Appendix C): trace_process (1 normal, 2 average/smooth, 3 envelope), trace_result
  (1 acquisition, **2 TrendPlot**, 3 touch hold), misc (bit 7 = DC), y unit and x unit codes (1 V,
  2 A, 3 Ω, 5 F, 7 s, 10 Hz, 11 °, 12 °C, 13 °F, 14 %, 15 dBm50, 16 dBm600, 17 dBV, 18 dBA), y zero,
  x zero (first sample from trigger), y resolution, x resolution, date and time stamp. Sample block:
  format byte (bit 7 signed, bit 6 min/max pairs, bits 0–2 bytes per sample), overload / underload /
  invalid marker values, count, samples. Roll mode gives ack 2. ESC aborts a transfer.
- Verified waveform shapes: normal trace 500 points in the current setup (1000 earlier); TrendPlot
  trace = 240 min/max pairs, 0.5 s apart after ~1 minute, unfilled points = the invalid marker (255).
  The **underload marker was 0, which is also a legitimate sample value**: decoding must not throw away
  zeros as underload for min/max TrendPlot data without checking (record what the meter does at the
  bottom of range during the bench session). Expect the x resolution to grow as a TrendPlot record
  gets longer (inference; confirm on a long run).
- QS block (verified): `#0`, then nodes of header (0x20, or 0xA0 for the last), id, 2-byte length,
  data, checksum (sum of data). The owner's block had 29 nodes, channel-paired ids (10/20, 11/21,
  12/22, 14/24, 17/27…), and a final text node holding the screen annotation ("A 200mV", "B 2 V",
  "T: 10µs", "AUTO", "TREND"). Meanings are unknown beyond that.
- A transfer at 19200 takes ~3.5 s end-to-end for capture (open, ID, PC, IS, QW, PC back).

**Bench findings (2026-11-29), errata to the facts above** (details in `docs/hardware-notes.md`, "Fluke
123 ScopeMeter"; recordings in `src/freescope/instruments/fluke/sim_data/123/`):
- **No TrendPlot exception for 0.** In a TrendPlot, 0 is the underload marker: in a held-step staircase,
  zeros appeared only from the step where the meter's own reading went off scale (9.9E+37), never while
  it was on scale. Zeros are masked like any other underload value. (One staircase, channel A, charger
  connected.)
- Markers come from each block header and differ by channel, setup and mode (scope min/max: invalid 0,
  underload 18). Underload and overload are thresholds: signed samples were seen below the underload
  number.
- The TrendPlot step grew as the record filled (0.5 s early, 7.5 s at 21.6 min) and the record rescaled
  itself. The admin stamp is the time of the newest pair. A's TrendPlot coupling byte was 0 although A
  was DC coupled.
- `QW 11` / `21` still return a normal trace while TrendPlot is on.
- `QM` 13–18 / 23–28 outside TrendPlot, and `QS` of an empty register, give ack 2 with ST word **0**. The
  meter also refuses some good commands with ack 1 (`QW`, `QM`, `QS`, `PC`), so they are retried.

Existing FreeScope architecture (what this changes)
- `freescope.service.server.ScopeService`: loopback TCP server owning **one** VISA transport, one
  `Broker` (holder/queue/override), a `TransferGuard` (Hantek-specific recovery), events to
  subscribers, ops `hello, acquire, release, bye, write, write_raw, read_raw, query, timeout, status,
  activity, ask_release, override, shutdown, subscribe`. Clients (`RemoteTransport`) run the Hantek
  driver (`Scope`) locally and forward transport ops.
- `freescope.desk.worker.ScopeWorker` is the GUI's only scope-talking code, on its own QThread.
- CLI: click group in `freescope.cli` with global `--fake/--resource/--direct/--json/--wait-scope`.
- pytest plugin: `scope` fixture, `--freescope-*` options.
- `Capture` / `Trace` in `freescope.waveform`; Fluke traces use `sample_resolution` (already ported).

## 4. Approaches

1. **One service for every instrument (chosen).** The service owns all instrument connections, each
   with its own broker/lock, so e.g. pytest holds the Hantek while the GUI logs the Fluke. Keeps every
   sharing behaviour the owner relies on; "Capture all" and mixed logs talk to one service. Cost: every
   message names an instrument; status, tray and GUI status bar are reworked.
2. One service process per instrument. Less service change, but several tray icons and processes, and
   cross-service coordination for Capture all and logs.
3. No service for the Fluke; GUI and CLI open COM6 directly behind a file lock. Quickest, but no
   sharing while the GUI logs, no status, waiting or override: not "like the Hantek".

The owner picked 1: it is the only option where the Fluke matches the Hantek in sharing as well as
features.

## 5. What gets built (decided with the owner)

### 5.1 Models and the instrument registry
- Each model has a **description**: id, display name, connection type, channels (Hantek CH1/CH2,
  Fluke A/B), what it can capture (normal / min-max / trend), readings it offers, actions it supports,
  whether it has a generator, whether it has a decodable setup. GUI panels, Add-instrument choices,
  logging choices and CLI help are driven from it.
- Models in this project: Hantek DSO2D15 (wrapping the existing `Scope`), Fluke 123. Fluke 190 is
  designed for (section 7) but not shipped unless its simulator work fits.
- Fluke models share one Fluke ScopeMeter protocol layer (framing, acks + ST explanation, binary
  blocks, QM / QW / QS parsing, baud handling). The 123 adds its trace numbers, QM field map, setup
  node map and limits. (My call: package layout `freescope.instruments` with the Hantek adapter and a
  `fluke` subpackage; the builder may rename.)

### 5.2 Service (approach 1)
- The service holds a set of **instrument slots**, one per configured instrument, each with its own
  connection, broker, recovery and status. The Hantek slot keeps today's transport ops and
  `TransferGuard` unchanged.
- Every client message names the instrument it is for. (My call: a message with no instrument means
  the Hantek, so the existing `Scope`/CLI/pytest code paths keep working unchanged.)
- The Fluke slot exposes one **transaction op** (my call): the client sends a command and the expected
  reply shape (ack only, ack + line, ack + binary blocks, ack + raw stream until quiet for QP), and the
  service performs the whole exchange atomically. Reason: serial framing, baud switching and ESC abort
  then live with the port's owner, so a client that dies mid-transfer can never strand the meter (A3).
  A drop or revoke never interrupts a transaction in progress: the service finishes it (or the link
  aborts it with ESC and drain when its own deadline passes), and only then hands the meter to anyone
  else, so the next holder always finds it idle.
- Baud: the service switches the meter to 19200 when it opens the port and back to 1200 before it
  closes it. (My call:) it closes COM6 after the Fluke slot has been idle for a short while so other
  software (e.g. FlukeView) can use the port, and reopens on demand.
- Status becomes per instrument: model, port/resource, connected, holder, waiting. The tray lists each
  instrument with its own colour/state; the GUI status bar shows the selected instrument's state.
- Protocol version (my call): `hello` gains a `protocol` field. A client that sends none is treated as
  protocol 1 (Hantek-only) and keeps today's message shapes, including the old single-instrument
  `status` and event layout, so existing installs, other venvs and older pytest plugins keep working
  (A1). A new client that meets an old service (no multi-instrument support in its `hello` reply) gets
  a clear "the running FreeScope service is older than this FreeScope; restart it" error; the GUI
  offers a Restart service button (only enabled when the old service has no other clients).
- Configured instruments are stored in one file the service and GUI both read (my call:
  `%APPDATA%\freescope\instruments.json`); Add/Remove in the GUI or CLI updates it and tells the
  running service.

### 5.3 GUI (owner chose mockup A, with C as an option)
```
┌ Capture ─ Log ─ Analyse ─ Report ─ Library ───────────────────┐
│ ▸ All instruments  │ Fluke 123 · COM6   │                       │
│ ● Hantek DSO2D15   │ settings (decoded) │      plot A, B        │
│ ● Fluke 123   ◀    │ readings (live)    │                       │
│ ○ Fluke 190        │ actions …          │                       │
│ + Add instrument…  │ [Capture A+B]      │                       │
└──────────────────────────────────────────────────────────────┘
```
- Capture tab gets an instrument list on the left (status dot, model, connection). Selecting one
  switches the settings panel and plot to it. The Hantek panel is today's panel, unchanged.
- **All instruments** at the top of the list switches to a stacked bench view (the owner's "mockup C"):
  one compact lane per connected instrument, each showing its name and status, a few key settings as
  text and its latest capture as a small plot, plus one **Capture all** button. Full controls stay in
  each instrument's own panel; clicking a lane's name selects that instrument. It is a second view of
  the same Capture tab, not a separate layout to switch the whole window to.
- **Add instrument…**: model drop-down, port drop-down, Scan (asks every USB VISA resource and COM
  port to identify itself, briefly, skipping ports the service already holds), and Remove.
- The current Fluke 123 tab is removed; its capture moves into the Fluke panel.
- **Log** tab (my call: logging mixes instruments, so it belongs beside Capture, not inside one
  instrument's panel), see 5.6.
- Fluke 123 panel:
  - Decoded settings (read-only, G4), refreshed after any action and on demand; unknown nodes hidden
    behind a "raw setup" view.
  - Live readings: A/B main and sub, plus TrendPlot max/avg/min with times when TrendPlot is on.
  - Capture: A, B or A+B; normal or min/max. A and B are stored as channels 1 and 2 with display
    labels "A"/"B" (my call; the ported code stores A as channel 1 only).
  - Actions: Auto set, Default setup (confirm), Arm single shot, Force trigger, Setups (save current to
    file, load a saved file, store to register 1–10, recall register 1–10), Screenshot (saved as PNG),
    Clock (show, sync to PC; prompt when the meter is more than a minute off), Keypad lock/unlock,
    Power off/on, Reset (confirm), Clear memories (confirm, explains it wipes saved setups, waveforms
    and screens).
  - TrendPlot: Download recording, readings stats; disabled with an explanation when TrendPlot is off.
- Errors use the ST error word ("Not allowed in the meter's current mode — put it in scope mode" etc.),
  never just "syntax error".

### 5.4 CLI
- Existing commands are unchanged and still mean the Hantek when no instrument is given (A1).
- Global `--instrument/-i NAME` (name from the registry, e.g. `fluke123`) for commands that make sense
  on several models: `capture`, `measure`, `watch`. A command a model doesn't support fails with a
  clear message listing what it does support.
- New commands (they do not exist today): `log` (section 5.6, readings from any instruments, so it
  names instruments per reading rather than taking `-i`) and `status` (every instrument's state from
  the service, like `freescope-service --status` but readable).
- Fluke-only commands under a group (my call: `freescope-cli fluke …`, taking `-i` when more than one
  Fluke is configured): `id`, `status` (IS + ST decoded), `readings`, `capture A|B|AB [--minmax]
  [--csv|--npz]`, `trend download [--csv]`, `trend stats`, `screen OUT.png`, `setup show [--raw]`,
  `setup save FILE`, `setup load FILE`, `setup store N`, `setup recall N`, `auto`, `default`, `arm`,
  `trigger`, `clock [--sync]`, `keypad lock|unlock`, `power on|off`, `reset`, `clear-memory --yes`.
- `instruments list|add|remove|scan` for the registry.
- `--json` works for all of them, as today.

### 5.5 Setup block: decode (read-only) and whole-block restore
- FreeScope parses the QS node list (verified structure, section 3) and maps known node ids to named
  settings per model (V/div, coupling, probe, timebase, trigger, mode/TrendPlot, etc.).
- The node map is filled in during a **bench session with the owner** (about 20 minutes): FreeScope
  records QS, the owner changes one setting on the meter, FreeScope records again and the differing
  nodes are labelled. The screen-text node gives cross-checks for free. Results are saved as test
  fixtures (real QS blocks + expected decoded settings).
- `setup save` stores the verbatim QS reply plus model, firmware and the decoded summary; `setup load`
  refuses a file whose node checksums fail or whose model/firmware differ, and sends the bytes
  exactly as received (A2), then waits ≥ 2 s.

### 5.6 Logging
Two kinds, both in CLI and GUI:
1. **FreeScope-driven log** while connected. The owner configures:
   - readings from any connected instrument (Hantek measurements; Fluke main/sub readings, TrendPlot
     stats), mixed freely in one log;
   - interval; stop condition (duration, number of rows, or manual);
   - optionally a full waveform capture every N rows, saved to the Library grouped with the log.
   Definitions can be saved and reused (presets). Missing readings leave an empty cell and are listed
   in the sidecar's error list; the log keeps running.
2. **Meter TrendPlot download**: the 123's own recording (min/max pairs, its units, its time step) plus
   the meter's max/avg/min with times, converted to PC time when the clock is synced (otherwise the
   meter's time is kept and flagged).

Sharing while a log runs (my call): the log takes each instrument's lock **per row**, not for the whole
run, so pytest and the CLI are only delayed by one reading at a time and nobody waits hours. Because
another program could change settings between rows, the log records each instrument's settings at the
start and checks a cheap settings fingerprint every row (the 123's QS block; the Hantek's settings the
row's readings depend on). A change is written to the sidecar with its row number and shown in the Log
tab, so numbers never silently change meaning. If an instrument is held or disconnected at a row's
time, that row's cells for it stay empty, the reason goes in the sidecar, and the log carries on.

Where the log runs (owner's decision): **in the program that started it** — the GUI (on a worker thread,
like captures) or the `freescope-cli log` process. The service only shares the instruments, as today;
it does not run logs. Closing the window while a log runs asks first ("Stop the log and close" /
"Keep running"); stopping, Ctrl-C or closing always ends the CSV cleanly and writes the stop time and
reason to the sidecar. Long unattended logging is done with the CLI in a terminal, or with the meter's
own TrendPlot, which needs no PC. A GUI log's readings queue like any other GUI request (the broker
serves waiting CLI/pytest clients first); a row that has to wait longer than its interval is stamped with
its real time and the delay is noted in the sidecar.

Output: a wide CSV per log, `time` (ISO 8601 with UTC offset), `elapsed_s`, then one column per reading
named `<instrument>.<reading> [unit]`; a JSON sidecar with the definition, instrument identities,
start/stop, interruptions and errors. Stored under the Library folder in `logs/` (my call: TrendPlot
downloads are logs, not Captures, because their units may be A, Ω, Hz or °C and the Capture model is
volts). The Library tab lists logs so they can be opened in their folder or the default CSV app;
nothing more (analysis is a non-goal).

### 5.7 Capture all
Captures every connected instrument (each in its own way: Hantek per its panel settings, Fluke A+B) one
after another, as fast as possible, and saves one Library record per instrument sharing a `group` id and
start time in the sidecar. The Library shows grouped records together; Report can include a whole group;
Analyse works on one record. The sidecar records each instrument's own capture time (A5).

When an instrument is held by another program, busy, or disconnected (my call): Capture all waits for
it as long as a normal capture would (the existing wait setting), then skips it. The group's sidecar
lists skipped instruments and why, and the GUI says so ("Captured Hantek; skipped Fluke 123: held by
pytest"). Capture all never fails as a whole because one instrument is unavailable, and never
overrides another program.

### 5.9 Waveform storage for Fluke traces
(My call, keeping saved captures compatible, A1.) `Trace` gains two optional fields, both absent for
every existing capture:
- `unit` (default "V"): the y unit from the QW admin block. Analyse and Report label values with it;
  analyses that only make sense for volts (dBV spectrum, the Hantek clipping check) are disabled for
  other units with an explanation.
- `envelope` (min and max arrays) for min/max traces. `volts` then holds the midpoint so every existing
  analysis still has one array to work on; the plot draws the band; Analyse and Report note "computed
  on the envelope midpoint".
Both are stored as extra arrays in the `.npz`, so older FreeScope versions still open the files (they
ignore the extras).

### 5.8 pytest plugin
(My call:) keep `scope` as is; add an `instrument` fixture factory, e.g.
`instrument("fluke123")`, sharing through the service like `scope`, with `--freescope-fake` giving the
simulated instruments.

## 6. Testing

- A **simulated Fluke 123** speaking the serial protocol byte-for-byte (acks, ST, QM, QW incl. TrendPlot
  traces and invalid markers, QS/PS, QP, clock, baud switch, ESC), seeded with real replies recorded from
  the owner's meter. Used by unit tests, service tests, `--fake`, the demo mode and the GUI tests.
- Service tests: two instruments held by different clients at once; a client killed mid-QW leaves the
  meter idle (the service finishes or aborts the transaction itself; no transfer is left running) and
  the next client's command works; the meter returns to 1200 baud when the service closes the port
  (idle close or stop); Hantek-only clients behave exactly as before (existing suite passes unchanged).
- Hardware tests (marked, opt-in), on the owner's bench wiring: Fluke A captures the Hantek generator at
  a set frequency (existing 600 Hz / 1.3 kHz loopback); Fluke B reads ~1 kHz from the 5 V reference
  with the timebase set suitably by hand or by recalling a stored setup; readings, TrendPlot download,
  setup save/restore round trip, clock sync, screenshot. Generator settings are always restored.
- Fluke 190: simulator only.

Bench work with the owner (my call on ordering): the setup-node mapping session, the underload check at
the bottom of a range, a long TrendPlot run (does the time step grow?), and choosing the screenshot
format happen early in the build, because the simulator and G4 depend on them. If a setup node can't be
identified in the session, G4 ships with the nodes that were, plus the screen-text node and the raw
setup view; unidentified nodes are listed as follow-up work, not guessed.

## 7. Fluke 190 (later)

Researched 2026-11-29 from Fluke's 2012 "190 family remote control and programming reference" (covers
190, 19xB/C, Series II): https://media.fluke.com/d602147f-0db6-43c4-8d91-b10800c14f4e_original%20file.pdf
(older edition: https://xdevs.com/doc/Fluke/190/FLUKE%20190%20Family%20Remote%20Control%20%26%20Programming%20Reference.pdf).
No hardware available; everything below is from documents, not verified.

Same family as the 123, which is why the Fluke layer is shared:
- Same two-letter commands, CR terminator, acknowledge digits 0–4, `#0` binary blocks and checksums,
  same QS node structure, same "PS only with a verbatim QS block, then wait 2 s" rule, and likewise no
  per-setting commands. So the 190 also gets read-only setup decoding at most.
- Link: 190 / 19xB/C use the optical port (PM9080 or OC4USB, a virtual COM port), 1200 baud at power-on,
  `PC` up to 19200 (19xC: 38400, 57600 with OC4USB). XON/XOFF software handshake. **Series II
  (190-xx2/xx4)** has a mini-USB device port that appears as "Fluke USB Serial Port COMn"; `PC` is
  accepted and ignored there.

Differences each Fluke model description must carry (so none of this may be hard-coded in the shared
layer):
- Channels: up to four (A–D) plus External; QM source codes 1–4 = A–D, 5 = External.
- QW trace numbers differ by model and mode. Series II: scope 10/20/50/60, persistence 12/22/52/62,
  reference 13/23/53/63, spectrum 14/24/54/64, ScopeRecord 10/20/50/60, TrendPlot 11/21/31/41. 19xB/C:
  12/22 envelope, 13/23 reference, 30 maths. (The 123 uses 10/20 min-max, 11/21 normal.)
- Sample width varies by mode (16-bit normal and TrendPlot, 8-bit min/max for persistence and
  ScopeRecord), which the 123 decoder already reads from the format byte.
- QM numbering differs (Series II readings 11/21/31/41, cursors 61–76).
- QP formats: Epson (0) everywhere; LaserJet/DeskJet/PostScript only on the original 190; PNG (11) on
  the 190C, sent in acknowledged segments (reply 0 next, 1 resend, 2 abort); 12 = 199C compressed colour.
- Extra commands: HO (hold), RP (replay screens, 196/199 only); setup/record memories 1–15 (some Series
  II 1–30) plus long-record slots 1001/1002; on Series II `RS` leaves the meter in HOLD.
- Baud handling per model (skip `PC` on Series II), and the transaction op must support the segmented
  QP transfer.
- The 190 Series III has no public programming manual; out of scope.

Prior art worth reading when the 190 is built: eddic/flukereader (Python; ID, PC, WT/WD, QM, QW,
segmented PNG screenshots), ScaleDIN/fluke19x-tools (lists undocumented commands, some can brick the
meter: never use them), sigrok fluke-dmm (199B readings only).

For this project: the 190 gets a model description and a simulator built from the documented tables, so
the shared Fluke layer is proven not to assume the 123's numbers. It is not offered in Add instrument
until it has been tested against a real meter (my call).

## 8. Left to the builder

- Module and class names, exact message field names, file layout under `freescope.instruments`.
- How the bench view lanes size themselves; exact panel layout and wording (follow existing FreeScope
  style and the colour tokens).
- Polling cadence and timeouts (measure them; the 123 at 19200 is the slow link).
- Screenshot decoding: pick the QP format easiest to turn into a PNG (likely a raster format; verify on
  the meter).
- How the Hantek adapter maps onto the model description without changing `Scope`.
- The order of work, as long as each step leaves the Hantek fully working.
