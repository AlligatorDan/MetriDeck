# Hantek DSO2D15 hardware quirks

> **MetriDeck** electronics test instrumentation reference — bench observations for Hantek oscilloscopes and Fluke ScopeMeters.

Observed on one DSO2D15 with firmware `3.0.0(230831.00)` in November 2026. The baseline bench used a 0-to-5 V, 1 kHz square wave on CH1 and the built-in generator on CH2. Individual tests used the settings described below. Other models and firmware versions may behave differently.

Early runs with the scope stopped returned frozen waveforms, so the freshness, sample-rate, and no-signal observations from those runs were discarded and repeated with the scope running. For practical guidance, see [lessons learned](lessons-learned.md).

## General command behaviour

- **Writes can be silently ignored.** For example, `:TRIGger:SWEep AUTO` sent while in SINGle
  read back `NORMal`, and a second write took. Every setter must write, read back and retry
  (up to 3 times).
- **Out-of-range or illegal values are ignored, not snapped.** The previous value is kept.
  - timebase `3e-4` or `1e-9` → unchanged
  - CH scale `0.003` or `7` → unchanged
  - probe `5` → unchanged
  - DDS type `BOGUS` → unchanged

  Some parameters clamp instead (see the ranges below).
- Measurement queries take about **0.7–0.9 s each**.
- The reply formats differ per command. For example, `:CHANnel<n>:OFFSet?` returns `-10` or
  `2.48`, and `:DDS:DUTY?` returns `50` or `0.002`. Parse every reply with `float()`.
- **Undocumented `:RUNning ON|OFF`, with `:RUNning?` → `ON`/`OFF`,** is run/stop.
  `:RUNning RUN`, `:RUNning 1` and `:RUN` do nothing. `:STOP?`, `:ACQuire:MODE?` and
  `:ACQuire:STATe?` time out.

## 1. Measurement items (`:MEASure:CHANnel<n>:ITEM? <item>`)

Replies are bare numbers, e.g. `5.120e+00`. The scope **returns `1.000e+03` for items it
can't compute**. That's indistinguishable from a real 1 kHz frequency, so detection has to be
by item, not by value.

| friendly | SCPI token | CH1 1 kHz square | CH2 flat | supported |
|---|---|---|---|---|
| vmax | VMAX | 5.040e+00 | 4.000e-02 | yes |
| vmin | VMIN | -8.000e-02 | -4.000e-02 | yes |
| vpp | VPP | 5.120e+00 | 8.000e-02 | yes |
| vtop | VTOP | 4.960e+00 | 4.000e-02 | yes |
| vbase | VBASe | 0.000e+00 | -4.000e-02 | yes |
| vamp | VAMP | 5.120e+00 | 8.000e-02 | yes |
| vavg | VAVG | 2.468e+00 | 2.162e-03 | yes |
| vmid | VMID | 2.480e+00 | 0.000e+00 | yes |
| overshoot | OVERshoot | 1.639e+00 (%) | 0 | yes |
| preshoot | PREShoot | 0.000e+00 | 0 | yes |
| period | PERiod | 1.000e-03 | 0 | yes (time) |
| freq | FREQuency | 1.000e+03 | 0 | yes (time) |
| rise | RTIMe | 6.000e-06 | 0 | yes (time) |
| fall | FTIMe | 2.000e-06 | 0 | yes (time) |
| duty | PDUTy | 4.980e+01 | 0 | yes (time) |
| nduty | NDUTy | 5.020e+01 | 0 | yes (time) |
| pwidth | PPULses | 4.980e-04 | 0 | yes (time); the firmware swapped the names |
| nwidth | NPULses | 5.040e-04 | 0 | yes (time) |
| — | VRMS, MARea, MPARea, PWIDth, NWIDth, RDELay, FDELay, RPHase, FPHase, TVMAX, TVMIN, PSLEWrate, NSLEWrate, VLOWer, VARIance, PVRMS, PEDGes, NEDGes | 1.000e+03 placeholder | 0 | **no** |
| — | VUPper | 9.980e+02 (garbage) | 0 | **no** |

**Invalid-measurement rule:** a *time* item (period, freq, rise, fall, duty, nduty, pwidth,
nwidth) that reads exactly `0` is unmeasurable, meaning no signal. Voltage items are always
valid; on a flat line they are small numbers.

## 2. Fresh acquisition

Trials (8 each, scope running) changed the CH2 scale 0.5↔1 V/div and checked the captured
peak-to-peak counts:

| method | correct | time |
|---|---|---|
| read immediately | 4/8 (stale frames) | 0.6–1.3 s |
| `:RUNning OFF` then `:RUNning ON`, then read | **8/8** | 1.1–1.9 s |
| `:TRIGger:SWEep SINGle`, wait for `:RUNning?`=OFF, read | 8/8 | 0.7–1.1 s |

- **Chosen: the run-cycle.** It only touches `:RUNning`, which reads back reliably.
- Single sweep is faster but leaves the scope **stopped**. Setting the sweep back to AUTO
  does *not* restart it (`:RUNning?` stays OFF), and the sweep writes are flaky.
- After `:RUNning ON`, empty packets come back until a new frame exists. Poll until data
  arrives or a timeout passes.
- The generator settles quickly: a new frequency appears in the first capture after the
  change (under 1 s). The first `:MEASure` query after a generator change already reflected
  it (about 0.9 s).

## 3. Offset sign

With CH2 at 1 V/div, offset +1 V and a 0 V input, the mean count was 24.86. So
**volts = count × vdiv / 25 − offset**, giving −0.006 V.

## 4. Ranges and steps (probe 1×)

- **CH scale:** 1-2-5 steps. Illegal values are ignored. Up to 10 V/div at probe 1×;
  `20`/`100` were ignored. The probe ratio multiplies the scale (at probe 10× the readback was
  `100`). The low end wasn't pinned (0.0005 and 0.001 were ignored with stale readback). The
  manual says the minimum is 500 µV/div (1×); treat 1 mV as the lower bound to be safe.
- **CH probe:** {1, 10, 100, 1000}. Other values are ignored.
- **CH offset:** clamps to ±50 V at 1 V/div (−100 → −50, 100 → 50), with 1-count resolution
  (vdiv/25), e.g. 2.5 → 2.48. The manual says the legal range depends on the scale.
- **CH coupling:** AC, DC, GND.
- **Timebase:** 1-2-5 steps from 2 ns to 100 s. Illegal values are ignored (1e-9, 3e-4,
  1000).
- **Sample rate:** `:ACQuire:SRATe?` is **stale or unreliable**: it read 500000 at every
  timebase. Use the sample rate from the waveform metadata instead (it matches the capture:
  5.000e+05 at 500 µs/div, 5.000e+04 at 5 ms/div, i.e. `4000 / (16 × tb)` in the verified
  cases).
- **Memory depth:** `:ACQuire:POINts?` = 4000 by default. See section 8 for deep memory.
- **Trigger level:** accepted −50 to 50 V, snapped to 0.04 V steps at the scale in use
  (0.123 → 0.12, 2.5 → 2.48).
- **Trigger slope:** `:TRIGger:EDGe:SLOPe` RISIng | FALLing | EITHer.
- **Trigger sweep:** AUTO | NORMal | SINGle. Writes are flaky; retry.
- **Trigger source:** CHANnel1 | CHANnel2.
- **DDS type:** SINE, SQUAre, RAMP, EXP, NOISe, DC, ARB1–ARB4. Unknown names are ignored.
- **DDS frequency:** clamps to 0.1 Hz – 25 MHz.
- **DDS amplitude:** clamps to 0.01 – 7 V (10 → 7, 0 → 0.01).
- **DDS offset:** clamps to ±2.5 V.
- **DDS duty:** effectively 0–100. It reads back 0.002 for 0 and 99.998 for 100. Meaningful
  for SQUAre.

## 5. No signal (CH2, generator off, trigger on CH2, level 0.5 V)

- **AUTO:** data is returned (a flat line, 3 counts p-p), `:TRIGger:STATus?` = `NOTRIG`,
  freq `0.000e+00`, vpp `6.000e-02`.
- **NORMal:** only empty packets (`#9000000000`, 11 bytes) are returned. After a 2 s timeout
  `:TRIGger:STATus?` = `NOTRIG` and `:RUNning?` = `ON`. Raise `NoTrigger`.
- **SINGle (waiting):** the same, empty packets and `NOTRIG`.

## 6. Waveform metadata (`PRIVate:WAVeform:DATA:ALL?`, header [29:128])

- `struct 'cc 16x 7s7s7s7s cccc 9s 6s 9x 9s 6s 10x'` is confirmed:
  - V/div per channel, e.g. `2.0e+00`/`1.0e+00`
  - enable flags `1100` / `1000` / `0100`
  - sample rate `5.000e+05`
  - multiple `000001`
  - trigger time `+0.00e+00`
  - acq start `000013`
- The **run and trigger flags (bytes 29–30) always read `0`**. Don't use them; use
  `:TRIGger:STATus?` instead.
- With both channels on there are 8000 bytes; with one channel, 4000 bytes, contiguous.
- **Empty packet:** `#9000000000` (11 bytes) means no data available yet. It appears
  after run-cycles, after generator changes, and while waiting for a trigger.
- A full 2-channel transfer takes about 0.5 s; one channel about 0.2–0.3 s.

## 7. Clipping and probe ratio (probed after the final review)

- **Clipping:** an overdriven input pins samples at **127 / −128 counts**. Example: the 0–5 V
  square at 0.5 V/div gives 1992 samples at 127. The scope's own VMAX then reports a plausible but
  wrong 2.54 V (127 × 0.5 / 25), so clipping has to be detected from the samples.
- **Probe ratio:** at probe 10× and 20 V/div, the waveform metadata says `2.0e+01` and
  `:SCALe?` says `2.000e+01`. Volts from the metadata match the scope's VMAX (51.2 vs 50.4 for
  the 5 V square displayed ×10). So the metadata V/div already includes the probe ratio.
  `:OFFSet?` read `0`.

## 8. Deep memory (`:ACQuire:POINts`, probed 2026-11-18, `tools/probe4_deepmem.py`)

Evidence: `tools/probe4_results.json` (4K–400K), `probe4_results_4000000.json` and
`probe4_deep_log.txt` (4M, 8M). Bench: CH1 1 kHz square, CH2 generator 3 kHz sine, 500 µs/div.

| depth | channels | metadata srate | window | transfer |
|---|---|---|---|---|
| 4 000 | 1 or 2 | 0.5 MSa/s | 8 ms | < 0.5 s |
| 40 000 | 1 / 2 | 5 MSa/s | 8 ms | 1.3 s / 2.7 s |
| 400 000 | 1 / 2 | 50 MSa/s | 8 ms | 15 s / 30 s |
| 4 000 000 | 1 | 250 MSa/s (cap) | 16 ms | 154 s |
| 8 000 000 | 1 | 250 MSa/s (cap) | 32 ms | 307 s |
| 4 000 000 | 2 | 125 MSa/s (cap) | 32 ms | 296 s |
| 8 000 000 requested | 2 | reads back `4000000` | 32 ms | 297 s |

- Accepted depths: 4000, 40000, 400000, 4000000, 8000000.
- **srate = points / (16 × timebase)**, capped by both channel count and memory depth (fast timebases
  probed 2026-11-22 at 10 ns/div, 100 ns/div, 500 ns/div across 4K/40K/400K):
  - **4K / 40K (shallow):** capped at **1 GSa/s** (1 channel) and **500 MSa/s** per channel (2 channels).
  - **400K / 4M / 8M (deep):** capped at **250 MSa/s** (1 channel) and **125 MSa/s** per channel (2 channels).
  Above the cap the captured window grows past 16 divisions instead.
- With two channels, depth is capped at 4M per channel (an 8M request reads back 4M).
- The transfer uses the same packets as 4K: 4000-byte payloads, monotonic offsets, header
  `total` = points × channels. Two channels are **always interleaved in 2000-sample blocks**,
  whatever the depth.
- Throughput is a flat **≈ 26 kB/s** (≈ 0.15 s per 4000-byte packet), so deep captures are slow:
  budget about 40 s per million samples per channel.
- `:ACQuire:SRATe?` lags a depth change; read the srate from the waveform metadata.

### Abandoned deep transfers and depth settling (probed 2026-11-18/19, `tools/probe9*`, `tools/probe10*`)

Evidence: `tools/probe9_results.json`, `probe9d_results.json`, `probe9f_results.json`,
`probe10_results.json` (script `probe10_jam_recovery.py`) and their logs.

- A depth change reads back at once (≤ 0.2 s); the first data packet arrives ≈ 0.35 s after a
  run-cycle at 4M.
- The scope keeps one **transfer cursor**. Stopping a 400K read after 10 packets and querying
  again carries on from offset 40 000; other queries (`*IDN?`, `:RUNning?`) answer normally
  in between. The next complete read after an abandon took 29 s at 400K — the scope finishes the
  abandoned transfer first.
- Probe 10 method: every case first tries to reach a known-good state (reopen USB, wait for a normal
  4K transfer), then sets 400K, run-cycles, reads 10 data packets (offsets 0 … 36 000) and stops:
  the abandon. Then A: set 4000, reopen, run-cycle. B: set 4000, run-cycle, reopen. C: set 4000 and
  poll with no run-cycle, then run-cycle. D: set 4000, run-cycle, reopen, run-cycle. E: drain at
  400K, set 4000, run-cycle.
- **The cursor survives a depth change, and the old transfer can still be finished** (probe 10
  case C). C started jammed (from B, below), and its abandon step (set 400K, run-cycle, 10 packets)
  got offsets 40 000 … 76 000 with `total` 400 000: B's transfer, resumed at its cursor. After
  `set 4000` with no run-cycle the rest of that transfer kept coming (offsets 80 000 … 396 000,
  `total` still 400 000, 80 packets in ≈ 12 s), then normal 4K frames (12.9 s after the depth
  change); a run-cycle after that gave a normal 4K frame at once. (Probe 9 logged ≈ 14.5 s of empty
  packets in the same window, about the time the rest of the transfer takes either way.)
- **What jams it: a run-cycle while that old transfer is unfinished after a depth change**
  (probe 9d F/G; probe 10 A, B, D: only empty packets for the 60 s polled). Every waveform query
  then returns an empty packet (120 s with run-cycles every 2 s in 9d).
- **What un-jams it: the old transfer's own depth and a run-cycle.** Setting 400K again and
  run-cycling resumed the abandoned transfer at its cursor (offset 40 000: probe 10 C after B,
  E after D; also 9d G); nothing new started, and it could be read to the end. So the recovery is a
  capture at the depth of the interrupted capture (the library reads the old tail, then a new frame).
- **Reopening USB is not a reliable cure.** B's and D's jams survived the next case's reopen,
  120 s of polling and a run-cycle (more than 2.5 min). But A's jam was gone at B's known-good
  reopen (normal 4K after 0.19 s), and probe 9e recovered after a reopen; what made the difference
  is unknown. A reopen takes ≈ 1.1 s and keeps depth, timebase and channel scale; `:RUNning?` read
  `OFF` right after one reopen and `ON` after the others, so don't trust it then. A USBTMC device
  clear is not supported (`VI_ERROR_NSUP_OPER`).
- **Draining recovers cleanly:** after an abandon, reading the rest of the transfer (80–90
  packets, 12–14 s at 400K), then setting the depth and run-cycling, gives a normal 4K frame within
  1 s (probe 9d, probe 10 case E). `waveform.drain_transfer` reads until a packet's
  `offset + payload` reaches that packet's own `total`, so it works after a depth change too, as
  long as no run-cycle happened. The library does this: `capture(points=...)` drains an unfinished
  transfer before restoring the depth (so Ctrl-C during a deep read takes as long as the rest of the
  transfer would have).
- **A second Ctrl-C during that drain.** Restoring the depth then would leave the old transfer
  unfinished after a depth change, and the next capture's run-cycle would jam the scope. So the
  library leaves the deep depth set and warns `memory depth left at <n> because the abandoned
  transfer couldn't be finished; the next capture restores it`; that `Scope`'s next capture reads
  the rest of the old transfer first, then restores the depth (if that drain fails too, the depth
  stays). Through the service the same: the service would otherwise make the depth write wait for
  the whole rest of the transfer (minutes at 4M, past the client's socket timeout); `Scope.close()`
  then asks the service (`bye` with `restore_depth`) to finish the transfer and restore the depth
  at lock end.
- **A transfer someone else left in progress.** When a capture changes the depth, a `Scope` that
  hasn't yet finished a transfer of its own makes one waveform query: after setting a smaller depth
  (a depth change without a run-cycle doesn't jam, and the query then costs one shallow frame), or
  before setting a larger one. If the packet isn't empty and doesn't complete its transfer (an old
  tail, which still carries its old `total`, or the start of a new one the query triggered), it
  reads that transfer to the end first (log: `finished a waveform transfer in progress ...`). This
  runs before the stopped-scope check, since a part-read transfer makes `:RUNning?` read `OFF`. A
  new program is therefore safe after a double Ctrl-C. (That a new transfer right after a 400K to
  4000 change is a 4K frame is what the fake does; the next hardware check confirms it.)
- **The scope service's handling.** Its `TransferGuard` watches the waveform packets it relays, so
  it knows when a transfer is part-read. Before it relays a depth write or a `:RUNning` write with a
  transfer part-read, it reads the rest of that transfer, logging `finished an abandoned transfer
  before <command> (<n> packets)`, and only then relays the write. A drain that fails is logged and
  the write relayed anyway (the client asked), with a warning that a run-cycle may jam the scope.
  At the end of a client's lock it drains a part-read transfer and then restores the depth, but not
  after a failed drain (`not restoring depth <n>`). The service never reopens USB for this.
- The fake scope models this (`FakeTransport`): the old transfer carries on after a depth change; a
  run-cycle before it ends jams it; the transfer's own depth plus a run-cycle resumes it at its
  cursor; `close()` changes nothing.
- **Not probed:** Single sweep, or a timebase or channel change, while an old tail is still coming
  after a depth change; whether an unread tail or a jam ever expires on its own.
- `:RUNning?` read `OFF` while a 400K transfer was part-read; `capture()` sets the scope running
  again after a deep read if it reports stopped.
- Hardware tests: `tests/hardware/test_hardware_deep.py` (400K two channels, 4M one channel,
  interrupted read, spectrum, jitter, glitch search); run log `tools/hw_deep_log.txt`.


## 9. Arbitrary waveform upload (`:DDS:ARB:DAC16:BIN`, probed 2026-11-18, `tools/probe6_arb.py`)

Evidence: `tools/probe6_results.json`, `probe6_log.txt`. CH2 = generator, 0.5 V/div,
generator at 1 kHz, 2 Vpp unless noted.

- **Format:** `:DDS:ARB:DAC16:BIN #5` + `8192` + 4096 points as uint16 little-endian, sent as
  one raw write. It takes about 0.5 s and returns nothing.
- **Codes are 12-bit, 0–4095.** 0 is −amplitude/2, 4095 is +amplitude/2, 2048 is 0 V (before
  offset). Upper bits are masked: a 0–65535 ramp came out as 16 ramps per period
  (dominant 16 kHz at a 1 kHz setting), so the value wraps modulo 4096.
- **Slot targeting:** the upload goes into the **currently selected** ARB slot
  (`:DDS:TYPE ARBn` first). A sine uploaded with ARB1 selected and a 25 % square with ARB2
  selected ended up in ARB1 and ARB2 respectively; ARB3 was untouched.
- **Reload:** after uploading into the selected slot, select another type and back
  (`:DDS:TYPE SINE` then `ARB1`) to be sure the new table is playing.
- **Frequency, amplitude and offset apply to ARB types** like any other shape: ARB1 at 2 kHz,
  1 V amplitude, +0.5 V offset measured 2 kHz, 1.02 Vpp, mean 0.53 V. Amplitude is peak-to-peak.
- The 4096 points are one period; the generator frequency sets the period.
- **A wrong-length upload probably hangs the scope's USB.** The first run of the probe sent a
  1000-point block; the scope then stopped answering (`Errno 10060`), USBTMC device-clear
  returned `VI_ERROR_NSUP_OPER`, a USB port reset didn't help, and only a power-cycle
  recovered it. The identical run without the wrong length completed cleanly. Always send
  exactly 4096 points. The library's `Generator.upload_arb()` and `metrideck arb` enforce this
  (`metrideck/arb.py`); the fake scope hangs on a wrong length too, so tests catch it.
- The bench probe left ARB1 holding a sine and ARB2 a 25 % square. Whether uploads survive a
  power-cycle wasn't tested.

## 10. Everything else in the manual (probed 2026-11-18, `tools/probe5_commands.py`, `probe5b_rest.py`)

Evidence: `tools/probe5_results.json`, `probe5_log.txt`, `probe5b_results.json`, `probe5b_log.txt`.
Every documented query was sent once; every settable command was written, read back and restored.
Not exercised: `*RST`, `:CALibrate:STARt/QUIT`, and writes to `:SYSTem:LANGuage/PON/LOCKed`.

### Commands that hang or stall the scope's USB

| what | effect |
|---|---|
| wrong-length `:DDS:ARB:DAC16:BIN` (section 9) | USB dead until power-cycle |
| `:SETUp:ALL <the string :SETUp:ALL? returned>` | USB dead until power-cycle |
| `:TRIGger:PATTern:LEVel? 1` | times out (no reply); the scope keeps working |
| capture in `:TIMebase:MODE XY` | waveform read times out; the scope recovered |
| capture with MATH displayed, operator DIVision (CH1 / CH1) | USB stalled mid-sweep, recovered on its own within a few minutes. The same capture with ADD worked (1.8 s, metadata shows only CH1/CH2, 8000 bytes: **math traces are not in the waveform data**) |

### Queries

- All other documented queries answer in 0.07–0.35 s.
- `:SETUp:ALL?` returns a 1783-character, 216-field `;`-separated string (readable, but don't write it
  back).
- `:SYSTem:LANGuage?` `ENGLISH`, `:SYSTem:PON?` `LATest`, `:SYSTem:LOCKed?` `ON`, `:SYSTem:GAM?` `12`,
  `:SYSTem:RAM?` `4`, `:CALibrate:STATus?` `1`.
- `:TRIGger:CAN|LIN|IIC:DATA? 0` → `255`.

### Acquisition

- `:ACQuire:TYPE` NORMal, AVERage, PEAK work. **HRESolution is ignored** (reads back the previous type).
  Unknown names are ignored.
- `:ACQuire:COUNt` (averages) accepts 4, 8, 16, 32, 64, 128, 256; other values are ignored.
- None of the types changed the waveform sample rate or the 4000-point frame.

### Channel extras

- `:CHANnel<n>:BWLimit` and `:INVert` take ON/OFF/1/0 and read back `1`/`0`. Inverted CH1 really is
  inverted in the waveform data (counts −65..0).
- `:CHANnel<n>:VERNier ON` allows fine scales (1.5, 2.3, 0.77 read back exactly; 3 → 2.96).
  **The waveform metadata V/div does not follow the fine scale** (0.77 V/div reported as 1.0), so volts
  computed from the metadata are wrong with vernier on. The library's metadata-vs-settings check
  catches this: `capture()` raises `ProtocolError` ("stale frame") instead of returning wrong volts.

### Timebase extras

- `:TIMebase:RANGe` = 16 × scale; writing it sets the scale (0.016 → 1 ms/div). Illegal ranges are
  ignored.
- `:TIMebase:POSition` (horizontal offset, s) accepts ±values freely.
- `:TIMebase:WINDow:ENABle/SCALe/POSition` (zoom) work; a zoom scale wider than the main scale is
  ignored. With zoom on, the captured frame is still the main timebase (4000 points, same srate).
- `:TIMebase:MODE` MAIN/ROLL/XY. ROLL returns a tiny 16-byte frame (the library rejects it); XY
  capture times out (see above). Captures need MAIN.

### Trigger extras

- `:TRIGger:HOLDoff` accepts 1 ns to 10 s.
- `:TRIGger:FORCe` with Normal sweep forces one frame (data arrives) and then leaves the scope
  **stopped** (`:RUNning?` OFF), like Single. *(Superseded by section 11: re-tested, forcing didn't stop
  the scope; the OFF here had another cause.)*
- `:TRIGger:MODE` accepts EDGE, PULSe, TV, SLOPe, TIMeout, PATTern, INTerval, UNDerthrow, UART, LIN, CAN,
  SPI, IIC. **WINdow is ignored** (reads back the previous mode). All their sub-settings read back as
  written; levels snap to the channel's count steps (1.0 → 0.96, 1.65 → 1.60 or 1.64), and
  `:TRIGger:LIN:ALEVel 1.0` read back 0.
- Clamps seen: UART data ≤ 255, UART width 5–8, SPI width ≤ 32. `:TRIGger:UART:BAUd` accepts any
  integer (12345 kept).
- These modes only *trigger* on a bus; there is no decoded-data query. Protocol decode stays a
  future feature.

### Measure, display, cursors

- `:MEASure:SOURce` CHANnel1/2 (MATH ignored), `:MEASure:ADISplay` and `:MEASure:GATE:ENABle` ON/OFF.
  `:MEASure:GATE:AY/BY` take screen positions ≤ 300; **a negative position can't be written back**
  (the starting value −200 couldn't be restored and stays 300).
- `:DISPlay:TYPE` VECTors/DOTS, `:GRID` REAL/DOTTed, `:WBRightness`/`:GBRightness` 10–100 (150 ignored).
- `:CURSor:MODE` OFF/MANual/TRACk. `:CURSor:MANual:TYPE` X or Y (XY → X). Cursor positions are
  screen pixels (AX ≤ 770); the `...Value?` queries return seconds/volts.

### Math and FFT

- `:MATH:DISPlay`, `:OPERator` (ADD, SUBTract, MULTiply, DIVision, FFT), `:SOURce1/2`, `:SCALe`
  (1-2-5; 3 → 2), `:OFFSet` all read back.
- FFT: `:SOURce`, `:WINDow` (RECTangle, HAMMing, BLACkman, TRIangle, FLATtop, HANNing), `:UNIT`
  (DB/VRMS), `:HCENter` work. `:HSCale` options depend on the timebase (at 500 µs/div only 125 k and
  250 k were accepted).
- Math results are not available over USB, only on the screen.

### Mask (pass/fail)

- `:MASK:EANBle`, `:SOURce`, `:MDISplay`, `:OUTPut`, `:SOOutput`, `:X`, `:Y` (divisions, 2 decimals)
  all read back. Enabling the mask didn't stop acquisition. No query returns pass/fail counts.

### Generator modulation and burst

- `:DDS:WAVE:MODE ON|OFF` turns modulation on. `:DDS:MODE:TYPE` AM/FM, `:DDS:MODE:WAVE:TYPE`
  SINE/SQUAre/RAMP, `:DDS:MODE:FREQ` (10 and 100 Hz accepted, 100 kHz ignored),
  `:DDS:MODE:DEPThordeviation` (AM depth %, 120 accepted; FM deviation Hz).
- AM works on the output: 2 kHz sine, 200 Hz AM, 100 % depth → per-ms peak-to-peak 5 to 100 counts.
- `:DDS:BURSt:SWITch`, `:TYPE` (INFInit/N_CYCLE), `:CNT` (1–100; 0 → 1) read back. A 3-cycle
  burst fired with `:DDS:BURSt:TRIGger` wasn't caught by the next capture (output flat); bursts need a
  trigger set up to catch them.

## 11. Limits and conventions for the remaining features (probed 2026-11-18, `tools/probe7_features.py`)

Evidence: `tools/probe7_results.json`, `probe7_log.txt`, plus an index-syntax check run by hand
(results below).

- **Generator modulation:** `:DDS:MODE:FREQ` accepts 1 Hz–50 kHz (100 kHz was ignored in probe 5).
  AM depth clamps to 0–120 %. FM deviation clamped at 2000 Hz in this run (1e5, 1e6 → 2000;
  probably limited by the carrier frequency), so read it back.
- **Burst count** clamps at 1024 (10000 → 1024); 0 → 1.
- **WHEN** accepts EQUAl, NEQUal, GREAt, LESS for pulse, slope, interval and runt.
- **I²C address** 0–127 (clamps). **CAN ID** 0–0x1FFFFFFF (clamps). **LIN ID** 0–63 (clamps).
  **CAN DLC** 0 → 1, 9 accepted (library allows 1–8). **TV line** past 625 resets to 1.
  **SPI width** 3 was accepted (manual: 4–32; library allows 4–32). **SPI data** is clamped to the width
  (0xFFFFFFFF at 8 bits → 255). UART and CAN baud accept any integer (10 Mbaud, 2 Mbaud kept).
- **Times:** pulse width and timeout accept 7 ns and 11 s (manual: 8 ns–10 s; the library keeps the
  manual's range). Holdoff accepts 1 ns–11 s.
- **Indexed bus data** (CAN, LIN, I²C): write **`HEADER index,value`** (`:TRIGger:CAN:DATA 2,18`).
  The manual's `HEADER index value` form is silently ignored. Query with `HEADER? index`; the query
  without an index returns `0`. CAN and LIN have indexes 0–3. **I²C has indexes 0–7; querying index
  8 or higher times out** (the scope keeps working).
- **`:TRIGger:LIN:ALEVel` is broken:** writes of 1.0 and −1.0 read back 0, and 2.48 read back
  −4.6e10. The library doesn't touch it. (`:TRIGger:UART:ALEVel` behaves normally.)
- **Horizontal position doesn't shift the USB data.** At 0, +1 ms and −1 ms the CH1 rising edges
  sat at the same sample indexes (499, 999, … 1999, … 3499) and the trigger point stayed at the
  middle sample (index 2000 of 4000). Position only moves the screen view.
- **Averaging: not verified over USB.** CH2 flat line std 7.4 mV (normal) vs 7.8 mV (average × 256),
  but that noise is under one count (20 mV at 0.5 V/div), and `capture()` restarts acquisition right
  before reading, which may reset the average. The setting reads back; whether averaged frames reach
  USB is untested. Until then, average in Python across several captures if you need it.
- **UART data trigger offset (probe 8, `tools/probe8_uart.py`).** CH2 played one 8N1 frame at 1200 baud
  from ARB1 (verified on CH2: 104 samples per bit at 125 kSa/s). START and STOP conditions fire. The
  DATA condition fired for the byte shifted right by one or two bits, never for the byte itself:
  frame 0x31 → 0x18 and 0x0C fire; 0x55 → 0x2A and 0x15; 0x0F → 0x07 and 0x03 (0x31, 0x55, 0x0F,
  their reversals and inversions don't). Not yet checked against a real UART source, so the library
  sends the data value as given; verify against your board before relying on a data match.
- **`:TRIGger:FORCe` doesn't stop the scope.** `:RUNning?` stayed ON after forcing in Auto sweep and in
  Normal sweep with no signal (the OFF seen in probe 5 had another cause).
- **Trigger levels are stored per source channel.** After setting the UART source to CH2, `:TRIGger:UART:ALEVel?`
  read CH2's stored level (1.6 V), not the 0 V it showed for CH1. The library journals a mode's levels whenever
  its source changes, so restore puts back the level that belongs to the restored source.

## 12. What a logged measurement costs and does to the scope (measured 2026-12-03)

Measured on the bench through the running scope service, 10 reads each, every read inside its own `hold()`
exactly as the log runner holds one instrument for one row. Nothing else was waiting for the scope, so the
wait for the lock was about 0 s and the numbers below are the instrument's own cost. **They are per-read,
not per-row:** a logged row also snapshots the instrument's settings inside the same hold - a `QS` block for
the Fluke, a dozen channel/timebase/trigger queries for the Hantek - so a row is slower than the row of this
table, and the runner's own row time is what to set the cadence from. Conditions: scope running at
**5 ms/div**, CH1 and CH2 on, 4K frame, CH1 on the 1 kHz probe-compensation output (it read 1000.0 Hz).

| read | min | median | max |
|---|---|---|---|
| `HantekSource.read(["ch1.freq"])` | 3.71 s | 4.32 s | 4.80 s |
| `FlukeSource.read(["A.main"])` | 0.31 s | 0.33 s | 0.36 s |

**What the scope does while a `measure` runs.** `Scope.measure` (section 1) is not a passive query:

- If `:MEASure:ENABle` was **off** it turns it on, which **brings up the measurement panel on the scope's
  screen**, and switches it off again afterwards. A panel that was already on is left on, so whether the
  screen changes depends on how the scope was set.
- It then takes a **fresh frame**. On a **running** scope that means a run-cycle (`:RUNning OFF`/`ON`,
  section 2) and a 4K frame read back, which is also how clipping is detected; a **stopped** scope hands
  over its frozen frame with no run-cycle, and `measure` does not restart it.
- Only then come the item queries, one `:MEASure:CHANnel<n>:ITEM? <item>` per item, **0.7–0.9 s each**
  (General command behaviour).

So the cost of a Hantek row is dominated by the fresh frame, and it **depends on the timebase: slower
timebases cost more**. While a log of a Hantek reading runs on a running scope, the acquisition restarts for
every row, and the measurement panel is toggled each time unless it was already on. The Fluke's 0.3 s is one
`QM` query at 1200 baud (F2), with no acquisition involved.

**What to ask for.** A log's `--every` is a requested cadence, so set it to at least 1.5 × the row time you
measured. From the reads above that is roughly **7.5 s** for a Hantek frequency at 5 ms/div, and roughly
**every 0.5 s** for a Fluke-only log - both are **starting estimates**: the row's settings snapshot is not in
those numbers, and at 0.5 s a meter row can still start late. Asking for faster rows is not an error - the
runner never starts two rows less than half an interval apart - but the rows come late, and a row that
starts more than **half an interval** after it was due is journaled once as a `delay` and counted in the
sidecar.

**Bench runs of `tests/hardware/test_logging_hw.py` (2026-12-03):** `test_hw_log_hantek_and_fluke`
(`feat/logging` at `e8c6875`) **passed** in 92 s (`-m "hardware and not trend"`). Bench: scope running at
5 ms/div with CH1 on the 1 kHz probe-compensation output; generator set by the test to a 1.3 kHz sine at
0.2 V into meter input A; meter at 500 µs/div, 200 mV/div on A, TrendPlot off, on the owner's external
supply. The meter's A reading before the log was 0.1135 V. The scope's measurement panel was already on, so
the log did not change the screen.

- **Turns, measured by the test's calibration (three of each):** the Hantek waited 0.00–0.02 s for its turn
  and held it 7.45–8.28 s per row; the meter waited 0.00 s and held it 1.16–1.17 s. A row took 9.45 s, so the
  test asked for rows every 14.18 s for 30 s. A Hantek row costs about twice the bare read in the table
  above (4.3 s), because of the settings snapshot taken in the same hold.
- **The log:** 3 rows (2.12 expected from the interval; the first row is at 0 s). The Hantek was read in
  3 of 3 rows at 1000.0 Hz, the meter in 3 of 3. The log held the scope for 4 turns of 3.75, 8.95, 7.52 and
  7.33 s. Stop reason `duration`; no journal events (no `delay`, no failed reading).
- **A second connection during the log:** the probe waited 4.19 s for its turn, less than one 8.28 s log
  turn, then measured in 4.20 s and read 1000.0 Hz. The log neither starved it nor lost a row to it.
- **Restore:** the test's connection reported its saved settings back and read back that way, and a
  read of the generator after the test gave the owner's settings (off, ramp, 1 MHz, 0.8 V).
- **TrendPlot download with the meter's clock 20 s off:** `test_hw_trend_download_clock_offset` **passed**
  in 15 s on its rerun (`-m "hardware and trend"`, TrendPlot running with A and B on; the test as changed
  in `0b7aacd`, the rest at `e8c6875`). It calls the exporter, `save_trend_log()`, directly on a shared
  service client opened on the registered port, not the `fluke trend download --log` command; the command's
  routing is covered by the offline tests. The meter's clock, set to the PC's plus 20 s, read back +18.1 s
  from the PC's. The download rebuilt 241 rows from the meter's grids
  (A: 240 pairs every 2 s from 07:01:42; B: 240 pairs every 2 s from 07:01:40), took the PC's times, and
  measured the meter 17.2 s ahead, within the 2 s the meter's whole-second clock allows. The clock was then
  set back: it read 2.1 s behind the PC's, which the test accepts as back.
- **Setting the meter's clock lands late.** The test's first run failed: it fixed the target time before
  the write, and the write landed seconds later (waiting for its turn, reopening the idle port, reading the
  old clock), so the first export measured the meter 16.4 s ahead, not 20. That run took no separate readback of the
  clock, but the rerun's readback (+18.1 s against +17.2 s exported) shows the export follows the clock the
  meter has; the test now checks it against the offset read back from the meter. The same lag leaves `clock --sync` about 2 s slow: `sync_clock()`
  takes the PC's time before `WD` and `WT` go out, and the meter keeps whole seconds. Follow-up for the
  driver: take the time just before `WT`, or wait for the next whole second and send that one.
- **Bench note:** the first attempt read `OL` on A at every generator level because A's zero marker sat too
  low on the screen. Once the owner moved the marker up, A read 0.362 V rms for a 1 V sine.


# Fluke 123 ScopeMeter

Observed on one Fluke 123 with firmware `V02.04` on 2026-11-29, over the optical serial cable (COM6). Input A was on the DSO2D15's generator output and input B on its 5 V / 1 kHz probe-compensation reference. Other meters, models and firmware versions may behave differently. The recorded replies and the conditions of each run are in [`sim_data/123`](../src/metrideck/instruments/fluke/sim_data/123/) (`manifest.json`; recorder: `tools/record_fluke123.py`); the simulated meter and the codec tests use them. The command reference is Fluke's [Remote control and programming reference for the Fluke 123](https://assets.fluke.com/manuals/123_____rmeng0000.pdf).

## F1. Link and command behaviour

- 8N1. The meter powers on at 1200 baud; `PC 19200` switches it for transfers. A meter left at 19200 answers only at 19200, so MetriDeck looks at both speeds when it opens and sets 1200 again when it closes. No flow control for replies: waveform, setup and screen replies are binary and contain 0x11 and 0x13, so the port runs without XON/XOFF. Software flow control is on only while a `PS` block is sent (F5a).
- Every command is two letters, optional parameters and CR, and gets an acknowledge digit and CR: 0 ok, 1 syntax error, 2 execution error, 3 synchronisation error, 4 communication error. After a non-zero acknowledge, `ST` returns the error word. The reference says ESC aborts a transfer, but this meter ignores it: ESC sent 0.3 s into a `QW 11` at 19200 baud was followed by the remaining ~1.7 kB over about 1 s, and ESC 2 s into a `QP` by the whole screen (7905 bytes, 20 s, with pauses of up to about 1 s between bands). Commands sent meanwhile go unheard, and their acknowledge would be read from transfer bytes; this desynchronised the first bench run of `test_hw_link_left_at_1200` (2026-11-30). So after an abandoned transfer MetriDeck sends ESC and then reads and discards until the line has been quiet for 1.5 s.
- **The meter sometimes refuses a good command with acknowledge 1.** Queries sent again were accepted. Seen on:
  - `QW` while the meter was re-acquiring after a signal change, twice in a row (error word 2);
  - `QM 13` and `QM 23` while TrendPlot was on;
  - `QM 11` / `QM 12` during the scope-mode DC sweep (error word 2, once 0; the recorder noted these and moved on);
  - `QS 9`, once (error word 2);
  - `PC 1200` while closing. That left the meter at 19200 until the link learned to ask again.

  MetriDeck retries read-only queries and `PC` up to three times (pauses of 0.3, 0.6 and 1.2 s) after acknowledge 1, 3 or 4. It doesn't resend actions or `ST`.
- **Acknowledge 2 with error word 0** came back for `QM 13`–`18` and `QM 23`–`28` with TrendPlot off (all twelve, recorded in scope mode) and for `QS <n>` of an empty setup register (all ten registers were empty; one of the `ST` reads that followed timed out). The manual's error bit 3 ("not valid in the present state") didn't appear in these cases.
- `CV` answers `1993.0`.
- `IS` read 13416 (auto-ranging, battery connected, power adapter connected, triggered, on), 13408 (the same without auto-ranging) and 9248 (on, battery connected, not triggered, no adapter). All three also have bit 1024 set, which the manual doesn't name.
- **The meter's clock had never been set:** `RD` read `1995,1,1`. Every waveform stamp from these runs is in 1995.

## F2. Readings (`QM`)

- Fields: 11 / 21 main reading A / B, 12 / 22 sub reading, 13 / 23 maximum, 14 / 24 average, 15 / 25 minimum, 16–18 / 26–28 the times of maximum, average and minimum. 13–18 and 23–28 exist only while TrendPlot is on, so `QM 13` is how MetriDeck tells whether it is.
- Values look like `-0.016E+00`. `9.9E+37`, with either sign, means no reading. In the DC staircases, A's readings went to `±9.9E+37` once the level was far enough off scale.
- Which quantity is main and which is sub follows the meter's display. In the first recording A's main reading was V AC and its sub reading V DC; for the TrendPlot staircase the main reading was V DC.
- TrendPlot's times are seconds since midnight on the meter's clock (`21.73E+03` goes with a waveform stamp just after 06:02).

## F3. Waveforms (`QW`)

- `QW 11` / `21` is the present trace of A / B, `QW 10` / `20` its min/max record. A reply is an administration block (31 bytes: process, result (1 acquisition, 2 TrendPlot, 3 Touch Hold), coupling, y and x units, y and x zero, y and x resolution, date and time stamp) and a sample block (format, overload / underload / invalid markers, count, samples), each with a checksum.
- **For min/max data the count is the number of pairs:** a count of 250 is followed by 500 values.
- Recorded in scope mode at 500 µs/div: `QW 11` / `21` had 1000 signed 2-byte samples, 5 µs apart; `QW 10` / `20` had 250 unsigned 1-byte pairs, 20 µs per pair step. Both cover 5 ms. In the TrendPlot recording the normal trace was again 1000 samples, 200 ns apart.
- **While TrendPlot is on, `QW 11` / `21` still return a normal trace** (result 1), and `QW 10` / `20` return the TrendPlot record (result 2).
- Roll mode was not recorded. The manual says `QW` is refused with acknowledge 2 there.

### Markers come from each block's header

| data | overload | underload | invalid |
| --- | --- | --- | --- |
| scope `QW 11` (A), first recording | 14070 | −14087 | −32767 |
| `QW 11` (A), DC sweep at 500 mV/div, and the later trace taken with TrendPlot on | 14491 | −13666 | −32767 |
| `QW 21` (B), both recordings | 17294 | −10873 | −32767 |
| scope `QW 10` / `20` (A and B) | 238 | 18 | **0** |
| TrendPlot `QW 10` / `20` | 250 | **0** | **255** |

They differ between channels, setups and modes, so MetriDeck reads them from every reply and never assumes them. In particular, 0 means "invalid" in a scope min/max block and "underload" in a TrendPlot record.

### Bottom of the range, scope mode

DC staircase on A from −1.4 to −2.5 V in 12 steps; 500 mV/div, DC, zero at the centre, manual range, so the bottom of the screen is −2.0 V (`qw11_sweep_*.bin`, `qw10_sweep_*.bin`).

- The owner watched the trace start to be cut off at about −1.8 V and leave the screen at −2.0 V.
- The underload number corresponds to about −2.14 V, below the screen edge, in both formats.
- **Signed `QW 11` samples go below the underload number** (−13719 and −13729 against −13666). The underload marker is therefore a threshold: a value at or below it is not a sample, and likewise at or above the overload marker. `QW 10` clipped at exactly 18.
- A step that is entirely off screen is all markers: 1000 samples of −13666 in `QW 11` (from −2.3 V), 500 of 18 in `QW 10` (from −2.2 V). At −2.2 V, `QW 11` still had three of 1000 samples above the marker (plus two at −13729, below it).
- The meter's own `QM 11` / `QM 12` readings read `±9.9E+37` from −2.1 V in this run.
- The recorded run was on battery. With the charger connected, channel A showed about four times more noise.

## F4. TrendPlot

- A record is 240 min/max pairs. Unfilled pairs hold the invalid marker (255) at both ends. Each reply has its own scaling and time step.
- **A running TrendPlot rescales itself.** In the staircase run the record was at y zero −0.15 V and 0.001 V/count before the steps, −1.5 V and 0.01 after the first step, and −3 V and 0.02 from the second.
- **The time step grows as the record fills:** 0.5 s after about a minute and a half, then 1 s and 2 s later in the same run (when it went from 1 s to 2 s the filled part was merged into half as many pairs), and **7.5 s at 21.6 minutes** (173 of 240 pairs filled, 1297.5 s; `qw10_trend_long.bin`). The changes between 2 s and 7.5 s weren't observed, and 7.5 s is not 0.5 s doubled a whole number of times, so don't compute the step: read the x resolution from each reply.
- **The stamp in the administration block is the time of the newest pair, not of the first.** At the long download it read 06:22:13, within a second of the meter's clock as recorded with it (06:22:12), and 173 pairs × 7.5 s matched how long TrendPlot had run (timed on the PC, about 19:29 to 19:51). MetriDeck keeps it as `meter_stamp` and derives `meter_start` as stamp − filled pairs × step, which is good to about one step.
- **In a TrendPlot, 0 is the underload marker.** In the staircase (`qw10_trend_sweep_*.bin`; one TrendPlot run, each level held while it filled its own pairs), −1.4 to −1.7 V plotted as counts 10, 75, 70 and 65 with no zeros. Zeros first appeared at −1.8 V, the step where the meter's own V DC reading went to `-9.9E+37`, and every settled pair from then on was 0. The screen edge was −2.0 V, and on the trend's scale at that moment (−3 V, 0.02 V/count) −1.8 V would have been count 60, well above 0. So a zero means "off scale", judged by the meter's reading rather than by the screen, and MetriDeck shows it as a gap. The evidence is one staircase on channel A, with the charger connected.
  - The design first assumed 0 could also be an ordinary sample in a TrendPlot, to be kept. The recordings showed no zero while the reading was on scale, so MetriDeck has no such exception.
  - A pair with a marker at either end is a gap at both ends. The long record has two pairs with only one end at 0, where the level changed within a pair.
- **Don't use a TrendPlot record's coupling byte:** A's was `0x00` (no DC bit) although A was DC coupled. B's record from the same TrendPlot had the DC bit.

## F5. Setup, screen and speed

- `QS` returns `#0`, then nodes (header `0x20`, or `0xA0` for the last; id; 2-byte length; data; sum checksum), then CR. The scope-mode block was 262 bytes and the TrendPlot one 243, with 29 nodes each. The last node holds the screen's annotation text, such as `A V 500mV B V 2 V T:500µs AUTO` or `A:V B:V TREND`; µ is byte 0xB5. What the other nodes mean is not yet known.
- `QP 0,0` returns Epson FX graphics; `screenshot()` took 20 s on the meter. The number before the comma (7417) is **not** the byte count (7898 bytes followed it), so the end has to be found by walking the commands. The picture is 30 bands of 256 columns, of which the left 240 × 240 dots are the screen.
- Opening the link takes about 2 s.

## F5a. Verified on the bench on 2026-11-30

- **After `RI` (reset) the meter answers at 1200 baud** (`test_hw_reset_baud`).
- **`PS` is flow-controlled:** while the meter takes a setup block at 19200 baud it sends XOFF and XON, which arrived ahead of the acknowledge when the port had no flow control (`b''`). MetriDeck turns software flow control on for the block and its acknowledge only, and skips XON/XOFF before the acknowledge; every other reply is binary-safe with it off. With it on, `PS` of a 264-byte block took about 2.2 s including the 2 s settle, and the acknowledge was clean.
- **A loaded setup reads back the same except nodes 17 and 27.** Each `PS` stored the second byte of both nodes as one more than was sent (00 02 … → 00 03 …), and a block whose nodes 17 and 27 were all zero (as made on the meter's own front panel) came back as `00 01 00 99 99 b1`. The annotation text and every other node came back exactly. What the two nodes mean is unknown (one per channel, judging by the ids).
- `DS` (default setup) worked: the text went from the owner's `A V 500mV B V 2 V T:500µs MANUAL` to `A mV 200mV T: 10µs AUTO`.
- `WD` / `WT` set the clock (`test_hw_clock_sync`; it read 1995-01-02 before).
- **Clock sync timing (checked 2026-12-12 on COM8).** `sync_clock` used to leave the meter about 2 s slow, because it sent `WT` with the second read before `WD`. It now sends `WD`, then sends `WT` 0.9 s before the next whole second, carrying that second. After a sync (1.76 s in all), 40 read-only clock reads put the meter between 0.15 s and 1.03 s ahead of the PC. Before the sync it had drifted 38 s slow. The meter seems to take the time as soon as `WT` arrives, about 0.15 s after it starts at the paced byte rate. So a 0.9 s lead lands about 0.75 s early: within 1 s, but a shorter lead would centre it.
- A `QW` cut off part-way, followed by close, leaves the meter at 1200 baud, once the abort waits out the transfer (`test_hw_link_left_at_1200`; see the note on ESC above).
- **"Calibration necessary" (status bit 128) follows the meter's clock.** It appeared once the clock was synced from 1995 to 2026, survived a power cycle and showed no message on screen. With the clock set to 2010 the bit was clear; with 2015, 2020 and 2026 it was set. So it reports that the meter's calibration is due by date (this one says 2009 in its `ID`), not a fault, and MetriDeck only shows it.
- **The meter honours XOFF from the PC.** `XOFF`, then `ID`, got nothing for 2 s; `XON` then released the reply; an `XON` in front of a command does no harm. MetriDeck sends XON in front of every command and after every ESC, so a stray 0x13 cannot leave the meter silent.
- **The meter sometimes mishears a command.** Over 15 back-to-back sessions (open, `IS`, `QM` ×4, twice, `QS`, close) about one query per session got acknowledge 1 (its ack came about 0.1 s late instead of 0.02 s), and in 4 of 15 one query got no acknowledge at all: three times the first command after `PC 19200`, once in mid-session after a `QM`. The meter then waits for the rest of the command until ESC. 160 raw `PC` switches and 200 raw `IS` queries in a row, and 48 raw open/switch/close cycles, had no such error, so it seems to come with the meter being busy after `QM` and `QS` rather than with the switch itself. MetriDeck therefore proves each new speed with an `IS` (ESC and again on failure), and resends a read-only query, after ESC, when its acknowledge has not come within 2 s, as it already did after acknowledge 1. With that, 35 sessions and 175 queries had no failure (12 recoveries). It is not the owner's external switch-mode supply: the same 35-session run (open, `IS`, `QM` ×4, twice, `QS`, close) on battery alone had 43 acknowledges 1 and 8 unanswered commands in 744 (6.9 %), and with the supply connected 67 and 8 in 770 (9.7 %); no failures either way. Actions are not resent; `ST` is not either, since a refused `ST` replaces the error word it was asked for.
- **Pacing the bytes stops the mishearing.** Sending each command one byte at a time, about 15 ms apart (a 10 ms sleep lasts about 15 ms on Windows with Python 3.10), gave 0 errors in 600 commands at 19200 baud, against 7 to 10 % of commands misheard when they were sent whole; at 1200 baud it gave 0 in 401. MetriDeck now sends every command that way (a `PS` block and ESC are written whole — superseded since for the 199C's `PS` block, which is now sent in 4-byte pieces with the same gap: see [199C-6](#199c-6-writable-settings-verified-on-the-bench-2026-12-07-to-2026-12-09)), which costs about 0.1 s for a six-byte command. The retry after acknowledge 1 and after silence stays as a safeguard.

## F5b. Setup nodes (mapped on 2026-11-30 and 2026-12-02)

The owner changed one setting at a time on the meter while MetriDeck read `QS` before and after; the 18 blocks are in `tests/fluke/setup_map/` (`00_trend_on_baseline.bin` … `16_restored_owner.bin`, plus `17_positions_a-3_b-3.bin` mapped on 2026-12-02 with both zero markers moved via the meter's MOVE menu). Node numbers are the ids in the `QS` reply; bytes are counted from the start of the node's data.

| Node | What changed it | Reading |
|---|---|---|
| 10 / 20 | A / B on and off, A coupling | bit 0x80: channel on; bit 0x40: AC coupled (else DC). Seen 0x80, 0xC0, 0x00. Both places on the meter that set A's coupling (the menu's AC/DC and the A meter options' "AC only" / "AC+DC") change this one bit. |
| 11 | A probe 1:1 → 10:1 | 0x01 = 1:1, 0x03 = 10:1. Node 21 (B) held 0x01 throughout. |
| 13 / 23 | A / B zero-marker position (MOVE menu) | 2-byte big-endian signed 16-bit count; `252` counts = 1 vertical division, positive above screen centre, independent of V/div range (changing A from 100 mV/div to 200 mV/div left node 13 unchanged). B sat 2 counts (0.008 div, 0.16 px) above A's grid, so MetriDeck uses `count / 252` for both. Since waveform samples are absolute volts (`y_zero = 0`), 0 V sits at `position` divisions above centre and the 8-division screen runs from `(−4 − position) × V/div` to `(4 − position) × V/div`. `QP` screenshots confirm the direction (+1 div put A 20 px above centre; −3 div put both 60 px below). |
| 14 / 24 | A / B range | byte 1: 0x04, 0x08 or 0x10 = 0.5, 1 or 2; byte 2: a signed power of ten. Volts per division = that × 10^byte 2, before the probe factor (the screen showed 2 V/div for 200 mV × 10:1). Seen: 500 mV, 1 V, 2 V, 5 V, 200 mV. |
| 31 | TrendPlot on → off | byte 0 bit 0x20 set while TrendPlot ran (20 01 00 → 00 01 00). Node 110 also went 00 03 → 00 00. |
| 101 | trigger slope | byte 1 bit 0x80: rising (0xA8 rising, 0x28 falling). |
| 102 | trigger source | 0x00 = A, 0x01 = B. |
| 103 | trigger level, and the source change | a signed 16-bit count, 252 per division above screen centre (F5c). The 2026-11-30 "324 per division" was read while the meter set the level itself, so it does not hold. |
| 111 | timebase | byte 1 × 10^byte 2 (signed) seconds is the 10-division screen: 05 FD = 5 ms (500 µs/div), 01 FE = 10 ms (1 ms/div); in ohms mode 02 FC (20 µs/div). |
| 12 / 22 | A / B reading | bytes 0–2 are the present reading, bytes 3–5 the one before it (F5c). Byte 1 was 0x03 in ohms mode. |
| 130 | — | the closing node: the annotation text MetriDeck already shows. |

Zero-marker mapping (2026-12-02):

| Marker | Count | Hex | Divisions |
|---|---|---|---|
| A centre | 0 | `0000` | 0 |
| A +1 | 252 | `00fc` | +1 |
| A +2 | 504 | `01f8` | +2 |
| A −1 | −252 | `ff04` | −1 |
| A −3 | −756 | `fd0c` | −3 |
| B "centre" | 2 | `0002` | ≈ 0 |
| B +1 | 254 | `00fe` | ≈ +1 |
| B +2 | 506 | `01fa` | ≈ +2 |
| B −1 | −250 | `ff06` | ≈ −1 |
| B −3 | −754 | `fd0e` | ≈ −3 |

Not identified, listed as follow-ups: nodes 17 and 27 (rewritten by every `PS`), 110 (with TrendPlot), 115 (00 → 01 after ohms mode and stayed), B's probe (node 21 presumably, never changed), and every value of a known node that was not seen. Switching to ohms mode also turned B off, changed the timebase and reset the trigger slope and level; choosing V DC again went back to scope mode.

## F5c. Settings written from the PC (bench, 2026-12-10 and 2026-12-11)

Each value below was written with `tools/map_fluke_setup.py write` (the edited block by `PS`, read back by `QS`, the other nodes compared) and checked on a `QP` screenshot unless the row says otherwise. The blocks, read-backs and screenshots are in the plan's bench folder (`bench-123/`). An edited `PS` on the 123 works like the 199C's; nodes 17 and 27 come back changed as in F5a.

| Setting | Node | Written and checked | Not offered |
|---|---|---|---|
| A / B range | 14 / 24 | `00 MM EE`, MM 04 / 08 / 10 = 0.5 / 1 / 2 × 10^EE V/div at 1:1: every 1-2-5 step from 5 mV to 500 V per division, on both channels. Changing the range can reset node 103 while the meter sets the trigger level itself. | |
| Timebase | 111 | `00 MM EE`, MM 01 / 02 / 05, seconds per 10 divisions: every 1-2-5 step from 20 ns to 2 s per division. | 5 s/div is accepted and reads back (the screen says 5 s), but `QP` then gets no answer; 10 s/div is refused (reads back 10 ms). |
| A / B position | 13 / 23 | any count from −1000 to +1000 at 252 counts per division (±3.97 div); −3 … +3 div and ±3.96 div checked on screen. MetriDeck offers ±3.96 div on a 0.04 grid, count = round(div × 252). | ±1001 is refused (reads back 0). |
| A / B coupling | 10 / 20 | bit 0x40: 0x80 DC, 0xC0 AC. | |
| B on / off | 20 | bit 0x80: 0x00 turns B off, 0x80 on. | A off (0x00 on node 10) reads back but the screen keeps A on. |
| A / B probe | 11 / 21 | 0x01 1:1, 0x03 10:1, 0x10 20:1, 0x04 100:1, 0x11 200:1, 0x05 1000:1. | 0x02 shows 1:1 and its meaning is unknown; 0x06, 0x07 and 0x08 are refused. |
| Trigger source | 102 | 0x00 A, 0x01 B. | |
| Trigger slope | 101 | byte 1 bit 0x80: 0xA8 rising, 0x28 falling (other bits kept). | |
| Trigger mode | 101, 110 | free run: node 101 byte 1 bit 0x20 set, node 110 `00 00`; on trigger: bit 0x20 clear, node 110 `00 00`; single shot: bit 0x20 clear, node 110 `00 01`. Byte 1 bit 0x20 was seen on the front panel (free run ↔ on trigger) and written with both slopes. The screen does not show free run or on trigger, but with on trigger and the level off the screen the meter stopped drawing (`QP` got no answer) and in free run it drew. After a single shot captures, the meter sets byte 0 bit 0x80 of node 110 (`80 01`); the screen then shows `SINGLE` and `Hold:A`. | Roll (node 110 `00 02`, seen on the front panel) also changes the timebase to 1 s/div and node 112. |
| Trigger level | 103 | signed count, 252 per division above screen centre, independent of the channel's position (with A moved ±1 div the marker stayed). Any count from −1000 to +1000 reads back (+3.96 and −3.96 div put the marker at the top and bottom of the screen; the front panel moves it 12 counts a step). MetriDeck offers ±3.96 div on a 0.04 grid. | 1001 is refused. While node 115 was 0x18 (as found) the meter overwrote a written level with its own; with node 115 at 0x00 (MANUAL) every write held. |
| A / B reading | 12 / 22 | bytes 0–2 are the reading, bytes 3–5 the one before it, which the front panel shifts along and a write leaves as it was. `01 01 01` V DC, `02 01 01` V AC, `03 01 01` V AC+DC, `04 01 01` V peak-to-peak, `07 00 01` crest factor, `0a 0e 01` duty cycle +, `0b 0a 01` Hz, `0d 07 01` pulse width +, `02 11 01` dB V AC, `01 11 01` dB V DC, `01 0f 01` dBm (the screen says 50 Ω). Each was seen on the front panel and written to both channels, and the screen showed its unit. | Kinds not seen (negative duty cycle and pulse width, other dBm impedances). |

Other nodes seen in the front-panel pass of 2026-12-11:

- **Node 115 is AUTO.** 0x18 as found, 0x1F after the owner pressed AUTO (which also changed both ranges, both positions, the trigger level and the timebase), 0x00 after MANUAL. MetriDeck refuses a trigger-level write unless node 115 is 0x00.
- **Node 112** went `ff 38` → `ff 30` → `ff 38` when the owner moved a trace and moved it back, and to `00 00` in roll mode: probably the horizontal trigger position, not settled and not offered.

## F6. Not yet verified on the real meter

Besides reading (identity, status, readings, empty setup registers, captures of A and B, a TrendPlot download, a screenshot), changing its baud rate and what F5a lists (`PS` setup load, `DS`, `RI`, the clock writes `WD` and `WT`, and a transfer cut off part-way), the following have run only against the simulator. `tests/hardware/test_fluke123_hw.py` covers some of them; add its results here.

- `AS`, `AT`, `TA`, `CM`, `SS`, `RS`, `GR`, `GL`, `SO` and `GD` have no hardware test (`SO` and `GD` are the next item).
- **Writing settings on the 123:** the values in F5c were written and checked with the bench tool; `set_settings`, `fluke set` and the panel's settings form on a real 123 are covered by `tests/hardware/test_hw_fluke_set.py` (`METRIDECK_FLUKE_PORT`).
  - **Hardware test, 2026-12-11** (COM8, the owner's MANUAL setup): 14 of the 16 settings passed at once. B position (−0.99 div) and Trigger level (−0.06 div) were skipped because their front-panel values are off the 0.04 grid, so the case could not set them back. With both set to grid values first (−1.00 div, 0.00 div), both passed. The meter then went back to the owner's setup, and reading it back showed no node changed.
- **Power off and power on:** follow the manual and are untested on the bench, deliberately not in the hardware tests because `GD` switches the meter off. `GD` switches the meter off and `SO` switches it on, and `SO` only works while the meter is on its power adapter. A meter that is off cannot answer the usual `ID` and `PC 19200`, so MetriDeck's `power off` first goes back to 1200 baud (where the meter will be when it is switched on again), sends `GD`, and then closes without trying to restore a speed on a meter that is off. `power on` opens the port at 1200 baud without identifying the meter, sends `SO`, reads the acknowledge and waits the 2 s settle time; only then (if the port is to stay open) does it identify the meter in the usual way. Whether a meter that is off really listens at 1200 baud, and what a meter that is already on answers to `SO`, are not known. The simulator models it: after `GD` it answers nothing but `SO`.
- **Channel B reference level:** in the recorded 500 µs/div scope-mode capture of the 5 V reference (`qw21_scope.bin`, wired without a probe), the samples ran from −0.80 to 5.42 V, 6.22 V from minimum to maximum, because of spikes at the edges (5th to 95th percentile: 5.27 V). The capture in `qw21_trend.bin` spans 6.30 V.

## F7. The scope service and meter slots

How the service shares meters (usage: [README, Several instruments](guides/troubleshooting-and-service.md#1-sharing-instruments-through-metrideck-service)). It is built on the behaviour above.

- The service has one slot for each meter in the instrument list, with its own lock, waiting queue, serial port and link, apart from the Hantek's. A slow transfer, such as the 20 s screenshot, holds up neither the Hantek nor another meter.
- Connecting sends nothing to a meter. The slot opens the port for the first command and, 30 s after nobody holds or waits for the meter, closes it, which sets the meter back to 1200 baud (F1). It also closes it after `GD` (sending nothing more), when the meter is removed from the list and its holder has let go, and when the service stops, after the transaction in progress.
- Each exchange that must not be split is one service operation: a command with its reply, a `PS` block, `RI` or `DS` with their settle and resync, and `GD`. A program that dies part-way therefore leaves no transfer half-done: the service finishes it, and an override waits for it.
- `--direct` is refused for a port the service has open. The old direct-connect Fluke 123 tab is gone: each configured meter now has a service-backed panel under the Capture tab (alongside the Hantek page and the **All instruments** bench view) plus the **+ Add instrument…** dialog, so all GUI meter reads, captures, setup operations, and **Ask to release** / **Override** share the meter through the scope service just like the CLI and `pytest`. (**Power on** / `SO` stays disabled in the meter menu because a meter that is off cannot be reached through the service.)
- **Verified on the bench:**
  - `tests/hardware/test_service_fluke_hw.py` (`test_hw_two_instruments_at_once`) **passed** on 2026-12-01 (31 s, PSU connected): with the Hantek's generator driving Hantek CH2 and Fluke input A at 1.3 kHz, the service held both instruments concurrently (`Hantek CH2` peak 1301.5 Hz, `Fluke A` peak 1302.2 Hz, 5 ms trace) and idle-closed the meter slot after 30 s back to 1200 baud.
  - `tests/hardware/test_desk_fluke_hw.py`: on the initial bench run (`4f1a4d4`), both `test_hw_capture_all_one_record_per_instrument` and `test_hw_fluke_panel_capture_ab` **passed** (36.72 s; `A` 1301.9 Hz vs 1300 Hz generator, `B` 1000.0 Hz). On the re-run after the `QS`-in-hold capture change (`13f6663`), `test_hw_capture_all_one_record_per_instrument` **passed** (capturing `Hantek DSO2D15` and `Fluke 123` together in one group), while `test_hw_fluke_panel_capture_ab` was **skipped** by its `_need_timebase` bench guard because the meter had been left on a faster timebase (2 ms trace at 500 kSa/s) during the walk-through rather than 0.5 ms/div.
  - `tests/hardware/test_logging_hw.py` **passed** on 2026-12-03: a 30 s Hantek + Fluke 123 log through the service with a second connection taking its turn during it, and a TrendPlot export of both grids as a log (`save_trend_log()` on a shared service client, the exporter behind `trend download --log`) with the meter's clock set 20 s off; both instruments through the service, not `--direct`; see [section 12](#12-what-a-logged-measurement-costs-and-does-to-the-scope-measured-2026-12-03).
- **Not yet run on hardware:**
  - Re-running `test_hw_fluke_panel_capture_ab` at 0.5 ms/div against the final Plan 3 changes (including zero-marker position scaling, `QS`-in-hold input selection, and wave A/B fixes).
  - The remaining service and multi-instrument behaviours have no separate hardware tests and have run only against the simulator and in-process fake service: two physical meters held concurrently, service-mediated **Ask to release** / **Override** / preemption on a real meter, `PS` / `RI` / `DS` / `GD` executed through a service slot, live `instruments scan` and hot-reload (`instruments add` / `remove`) against a running service, and TrendPlot captures through the service or GUI (`test_hw_trend_download` uses `--direct` / `Fluke123.open`).

# Fluke 199C ScopeMeter

Observed on one Fluke 199C with firmware `V08.04` (its `ID` reads `FLUKE 199C;V08.04;2009-11-05;ENGLISH,FRENCH,SPANISH,PORTUGUESE`) on 2026-12-05, over the optical serial cable (COM6). Input A was on the DSO2D15's generator output (1 kHz sine, 2 V, left on) and input B on its 5 V / 1 kHz square reference. MetriDeck recognises only an `ID` whose first field is `FLUKE 199C`; the 192C, 196C and other members of the family are not claimed. Other meters and firmware versions may behave differently. The recorded replies and the conditions of each run are in [`tests/fluke/fixtures/199c`](../tests/fluke/fixtures/199c/) (its README says which command and meter state each file is); the codec tests use them.

## 199C-1. Link, speed and clock

- 8N1. The meter powers on at 1200 baud. `PC 19200` was accepted at open and `IS` confirmed the new speed; the meter answered at 19200 for the whole session, and `PC 1200` on close left it at 1200, after which a plain `ID` answered (command trial, 13:51). Transfers at 19200 are much faster: `QS` came back in 1.75 s, and a screenshot in 16.6 s (about 95 s at 1200).
- Its clock reset to 1995 before the bench, and `WD` / `WT` set it as on the 123. Status bit 128, "Calibration necessary", was clear until the clock was set to 2026-12-05 (13:51) and set after it; MetriDeck only shows it.
- `CV` answers `1993.0`. `IS` words seen: 12360 (on, auto-ranging, not recording), 12364 (TrendPlot **recording**, bit 4), 12488 (as 12360 with bit 128), and 12616 (**in HOLD**, bit 256, not recording).

## 199C-2. Waveforms and readings

- **Traces:** `QW 10` and `QW 20` are the present traces of inputs A and B, in scope mode: 300 unsigned 8-bit min/max pairs (format 0x41), 8 µs per pair step, markers 247, 9 and 0. A at 4 mV per count was about 0 V of noise; B at 80 mV per count showed the −0.16 to 5.28 V square. With TrendPlot on, `QW 10`, `QW 20` and their `,S` forms are refused with acknowledge 2, and `QW 11` / `QW 21` are the TrendPlot of the readings (below). MetriDeck asks for no min/max record by number on the 199C (not benched).
- **Reading slots:** `QM 11` and `QM 21` are reading 1 and reading 2; the `QM` table with no numbers lists them. In scope mode with readings on, `QM 31`, `QM 41`, `QM 53`, `QM 61` and `QM 71` were refused with acknowledge 2. Reading 1 was `A 699 mV rms` (V AC) and reading 2 `A 1.000 kHz`. Node 51 of the setup says which measurement reading 1 is: byte 3 `03` is V rms (AC) and `04` is V peak-to-peak (owner-confirmed, 23:27).
- **Sources:** the `QM` table's source number 1 is input A and 3 is the meter input (in meter mode). Source 2 (input B) is an assumption that has not been seen on the bench.
- **Meter mode:** one valid reading slot (11, source 3, ohms, `QM 11` read 0.727E+03 at 730 ohm) and the relative slot 19, invalid while relative is off. `QM 21` and `QM 31` were refused, and `QW 10,S` / `QW 11,S` were refused in meter mode (no traces).
- **Screen:** `QP 0,0` gives Epson graphics with a 320 x 240 picture (the 352-dot bands' columns 320–351 are blank). MetriDeck reads it as 320 x 240.

## 199C-3. TrendPlot

- **Recording** is `IS` bit 4. `QW 11` and `QW 21` in TrendPlot are the record of **reading 1 and reading 2** (V rms and Hz in the run), not of inputs A and B. Its admin block says `trace_result` 0x02 (TrendPlot).
- A record is 1825 steps of 0.2 s (365 s), each a signed 16-bit triplet of minimum, maximum and average, in this order (format 0xE2), with markers 32767, −32767 and −32768 (which of them is which was not settled on the bench). The `y` scale is 0.001 V or 1 Hz per count; `x` resolution 0.2 s.
- **The stamp marks the record's first step**, unlike the 123, where it marks the newest. On the bench the stamp plus 1825 × 0.2 s was the moment the download finished (the stamp was 00:27:26 on the meter clock; the meter's clock ran 10 h 42 min 58.5 s behind the PC then). MetriDeck's `trend()` takes the stamp as the first step (`trend_stamp="start"`).
- The two records of one TrendPlot had the same stamp and step count, though downloaded 93 s apart.

### The recording rule, and what MetriDeck does about it

On a 199C that is recording its TrendPlot, **any `QM` or `QW` request** puts the meter in HOLD and ends the recording. This was measured three times on the bench, each time with the owner restarting the recorder: a bare `QM` (the reading table), a single `QM 11` and a `QW 11,S` (the header alone) each took the meter from 12364 (recording) to 12616 (HOLD). `ID`, `IS` and `RT` do not stop it, and `IS` read repeatedly while recording stayed at 12364. The owner restarted the recorder by hand (RUN) after each stop; MetriDeck never restarts a recording.

What MetriDeck does:

- Every `QM`, `QW`, `QS` and `QP` that MetriDeck sends to a 199C on its own is preceded by a status check: `IS` bit 4 is read, and a request the meter would answer by ending the recording is refused with `RecordingWouldStop` before it is sent. The check and the request go out as one reserved operation (`hold()`), so through the service no other program's command comes between them. A refused or silent request is not resent: the link's resend would be a second request the check never saw. A download the user has agreed may end the recording (`--stop-recording`, or Yes in the desktop app) is sent without that check.
- `QS` and `QP` are covered by that check as a precaution. The bench established what `QM` and `QW` do to a recording, and did not establish what `QS` or `QP` do to one, so their effect during a recording is not yet checked on the bench.
- `ID`, `IS`, `RT`, `RD` (the clock's date), `CV` (the interface version), and the link's own `ST`, `ESC` and `PC` are not part of that guard, nor are commands the user gives explicitly (setups, keypad, power, clock setting). `ID`, `IS` and `RT` were measured not to stop a recording. `RD` and `CV` were not measured during one: the desktop app reads `RD` on every Refresh, so if the bench shows it ends a recording, it must join the guard.
- **Residual window (not closed).** A recording started on the front panel in the instant between the `IS` check and the request cannot be prevented: the meter has no command that checks and queries in one step, and the serial link spaces the bytes. The window is as small as the transport allows. Whether to accept it is the owner's decision.
- **Raw service exchange (not guarded).** The service's `fluke_exchange` operation forwards a command as given, with no recording check, so a program that uses it directly can end a recording with a `QM` or `QW`. The meter layer's `QM`, `QW`, `QS` and `QP` are guarded; the raw exchange is not.
- A TrendPlot download of a recording 199C is refused unless the user asks for it. On the command line that is `metrideck -i fluke199c fluke trend download R1 --stop-recording` (or `--log R1R2 --stop-recording` for both readings), which says the recording ends. In the desktop app, "Downloading stops the meter's TrendPlot recording. Download anyway?" is asked first, and a No leaves the recording and the meter alone. The download reads a fresh `IS` at the moment of the click, so the question is about the meter as it is then.
- In the desktop app, a 199C's readings and settings pause while it records, with "Readings paused: TrendPlot is recording, and reading would stop it" and "Settings paused: TrendPlot is recording, and reading would stop it". The readings shown before the pause are cleared. A pause is not an error: nothing is sent to end the recording, and the next Refresh reads again once it has stopped. A log's readings and waveform reads go through the same refusal, so a log cannot read a recording 199C.
- Whether a 199C is recording is asked of `IS` alone. A stopped record is found by the download itself, which takes the record of each reading that has one and says which it left out.
- A record held in only one reading slot downloads alone, and the log says which reading it left out and why.

## 199C-4. Setup registers and the decoded setup nodes

- **Registers:** `SS 1`–`SS 15` are accepted, `SS 0`, `SS 16` and `SS 17` give acknowledge 2 ("parameter out of range"). On the bench `QS 1` and `QS 15` were read (each a 507-byte setup; the others were not read back), and the profile allows `QS` 1 to 15. **What `QS n` returns is the live setup, not what register n holds** (2026-12-14, [199C-6](#bench-run-2026-12-14-desktop-app)), so those reads say only that the registers answered. `QS 16` gives acknowledge 2, and `QS 0` seems to answer the active setup. Unlike the Series II reference, the 199C reads its stored setups with `QS n`. `RS 1` recalled a stored setup without holding the meter (`IS` stayed 12488), so `recall_holds` is False. (14:05 and 14:16 runs; the owner allowed the registers to be overwritten.)
- **Setup nodes read by `settings()`** (`setup_map_199c`), from the bench's `QS` captures and the front-panel changes the owner made while MetriDeck read `QS`:
  - nodes 14 and 24 are the A and B ranges: `0.8 × volts per division` with a 1:1 probe (500 mV = 0.4, 1 V = 0.8, 2 V = 1.6, 5 V = 4). Only two points are seen for each input, and a 10:1 probe would change the number; the rule is assumed beyond them;
  - node 111 is the timebase in seconds per screen (12 divisions): 200 µs/div = 24e-4, 500 µs = 6e-3, 1 ms = 12e-3;
  - node 102 is the trigger source: 00 = A, 01 = B, 02 = Ext;
  - node 51 is reading 1's measurement (above).
- **Nodes seen but not decoded:** node 113 follows the timebase at −1/6 of the screen, most likely the trigger position (not settled); node 103 is the trigger level and moves under AUTO LEVEL; node 115 holds flag bits that clear one by one as the front panel is changed by hand, probably Connect-and-View; node 140 changes with menu navigation and is not a setting; node 130 is the closing node, which changes on every recall (its text is `Active`); node 81's last byte differs between the live setup and a stored one.
- **Setting values remotely.** The owner approved one edited setup (18:21 run): `QS` read, node 111 changed from 12e-3 to 24e-4 with its checksum recomputed, and `PS` acknowledged in 2.48 s. The screen then showed 200 µs/div. So the 199C takes an edited setup; the rest of the setup was left as it was. The full map of writable settings, verified from 2026-12-07 to 2026-12-09, is in [199C-6](#199c-6-writable-settings-verified-on-the-bench-2026-12-07-to-2026-12-09); it corrects the range rule above (the probe was 10:1 in these captures, not 1:1).
- `AS` (auto set) was run once with the owner's approval and changed nodes 102, 103, 113, 130 and 140. `CM` has never been sent to the 199C, and MetriDeck does not manage its memories.

## 199C-5. Not verified

- On the bench, `GD`, `GL`, `GR`, the keypad, `TA`, `SO`, `CM` and `RI` were never sent to the 199C. So MetriDeck's power-off and keypad commands are untested on it. `DS` was sent once on 2026-12-08 with the owner's approval: the default setup is full AUTO (node 115 = 1f, A 500 mV/div at 10:1, 20 µs/div, input B off).
- Input B as a `QM` source (source 2): the table never named it on the bench.
- The settings writes 199C-6 verified are now also driven by MetriDeck's own set path (`set_settings`: the CLI's `fluke set` and the panel's settings form), each write backed up first and read back node by node. `tests/hardware/test_hw_fluke_set.py` covers that path end to end on the real meter; it passed on 2026-12-10, 2026-12-17 and 2026-12-29 ([199C-6](#199c-6-writable-settings-verified-on-the-bench-2026-12-07-to-2026-12-09)).

## 199C-6. Writable settings (verified on the bench, 2026-12-07 to 2026-12-09)

Each value below was written as an edited setup (`QS`, change one node and its checksum, `PS`) by `tools/map_fluke_setup.py write`, then read back with `QS`; the ones marked *screen* were also checked on a `QP` screenshot. Front-panel changes were recorded by `tools/map_fluke_setup.py watch` while the owner changed one thing at a time. The blocks, read-backs and journals are in [`tests/fluke/setup_map/199c`](../tests/fluke/setup_map/199c/), one screenshot per setting in its `shots/` folder. The meter's own encodings are kept: a 5-byte number is a 4-byte signed mantissa and a signed exponent, and the meter stores it **normalized** (trailing zeros of the mantissa removed: −100 µs is `ff ff ff ff fc`, not `ff ff ff 9c fa`). A write in another form reads back in the normalized one.

### AUTO, refusals and the way out

- **AUTO blocks writes.** While AUTO is on (`IS` bit 8 "AutoRanging", node 115 not 0; 1f is full AUTO / Connect-and-View, 18 the owner's earlier AUTO state), the meter refuses with acknowledge 2 ("not valid in the meter's present state") any `PS` that differs from its present setup. An identical setup is accepted. This was the cause of the refusals on 2026-12-07.
- **An invalid setup is not refused: it puts the meter in full AUTO.** An out-of-range value (A 10 mV or 2 kV, timebase 2 ns or 10 s, a trigger position too far for the timebase, position ±1500, input A off) is acknowledged, and the meter then reads back in full AUTO (115 = 1f, A 5 V/div, 20 ms/div). A probe code that does not exist is different: the probe falls back to 1:1 (code 02) and AUTO stays off.
- **Turning AUTO off remotely.** `DS` sets full AUTO, and the protocol has no key-press command (`GL` / `GR` only lock and unlock the keypad). `RS n` of a register that holds a setup stored with AUTO off does turn it off: `SS 15` (manual setup) → `DS` (AUTO) → `RS 15` + `AT` gave back the manual setup byte for byte, and edited setups were accepted again. Register 15 on the bench meter holds the owner's manual setup for this. Restoring a backup by `PS` after a fall into AUTO was accepted in most cases on 2026-12-09, and refused in two; `RS 15` + `AT` then `PS` of the backup recovered both.
- **MetriDeck's way out (desktop app).** A settings or reading write that finds AUTO on saves the backup, sends `RS 15` + `AT`, checks `QS` shows 115 = 00, and sends the setup AUTO had with node 115 = 00 (what MANUAL leaves) and the change, read back as usual. Register 15 is not read first: the first version read `QS 15` and refused a register "stored with AUTO on", and on the bench that refused a way out that worked, because `QS 15` answers the live setup (below). So the register is judged by the setup after the recall: an `RS 15` the meter refuses (an empty register) changes nothing, and a recall that leaves AUTO on is reported with the meter on register 15's setup and the backup of the one it had named. The whole way out ran on the bench meter on 2026-12-14 (below). The CLI's `fluke set` still refuses while AUTO is on.

#### Bench run, 2026-12-14 (desktop app)

The desktop app's own code on the 199C on COM6, driven by a script through the real window (the Hantek not used), with the owner's go-ahead to change the meter's setup; backups of every setup it had were saved first.

- **As found:** `IS` 14536 (AutoRanging on), live node 115 = `1b`, R1 B · V AC, R2 A · V peak-to-peak, input B on. `QS 1`–`QS 14` were refused with "invalid number of parameters", as on 2026-12-08. `QS 15` answered, with node 115 = `1b`.
- **`QS 15` is the live setup.** It matched the live setup in every node but 130, the closing node, whose value was the one the live setup took on the recall below. After a reading write to the live setup (R1 → A · Hz, below), `QS 15` showed that write too: it differed from the live setup only in node 81's last byte (`03` against `00`, as noted in 199C-4). A `PS` does not touch a register, so `QS 15` answers what the meter has now, not register 15. `RS 15` recalled a different setup altogether. MetriDeck's profile for the 199C says so (`qs_shows_live`): the memory list shows no contents for a register that answers, `metrideck fluke setup show --register N` warns that it is the live setup, and nothing is decided from it.
- **`RS 15` from AUTO turns AUTO off.** A Recall & capture of register 15: afterwards `IS` was 14528 (AutoRanging off) and node 115 `00`. The recalled setup was the owner's manual one: input B off (node 20 `0000`), both readings off (`--`), A 500 mV/div at 10:1, 20 µs/div, trigger on A.
- **`QW 20` is refused while B is off** (acknowledge 2, "not valid in the meter's present state"); `QW 10` answered (300 points at 1.25 MSa/s). A Recall & capture of A+B saved nothing as a result. It now captures the inputs the recalled setup has on, and says which it left out.
- **A reading write with AUTO off:** R1 → A · Hz, R2 left off: node 51 = `80 01 0b 0a 08` by `PS`, acknowledged, read back, and the `QM` table then named R1 A Hz. The first reading write from a PC on the bench; Hz's sub-options `0a 08` are confirmed. Settings showed it as "Reading 1: unknown (0x80010b0a08)", since the settings decoder knew only V rms and V peak-to-peak for node 51; it now names every kind the reading picker writes.
- **A refused write in the desktop app:** the false refusal above ("register 15 was stored with AUTO on") reached the Meters page on the GUI thread, put the tile back to what R1 showed and left the window running: the worker-thread crash fixed in commit `4f4d5d6` did not recur. The refusal notice stayed up after the recall took the meter out of AUTO; it now goes when the meter is given another setup from its panel.
- **`PS` of an AUTO setup from MANUAL turns AUTO on again.** The run's first backup (AUTO on, node 115 = `1b`) was loaded with `metrideck fluke setup load` while the meter was in MANUAL: acknowledged, `IS` 12488 (AutoRanging), and the setup read back as found but for node 103 (the trigger level, which AUTO moves) and node 130.
- **The way out, after the fix:** with the meter in AUTO, R1 → A · Hz from a Meters tile. MetriDeck saved the backup, recalled register 15 without reading it, and wrote the change: the status bar said "it was in AUTO, so MetriDeck recalled setup register 15 to turn AUTO off, then wrote the change with the ranges AUTO had chosen", `IS` was 14528 (AutoRanging off), and the setup differed from the one AUTO had only in node 51 (`80 02 02 01 01` → `80 01 0b 0a 08`, R1 A · Hz), node 115 (`1b` → `00`) and the trigger level AUTO had moved before the write. Input B stayed on, though register 15 has it off: the setup written is AUTO's, not the register's. R2 kept A · V peak-to-peak.
- **Left as found:** the first backup was loaded again at the end, so the meter was back in AUTO with R1 B · V AC and R2 A · V peak-to-peak.
- **Refusals with AUTO off were link errors.** About one `PS` in twenty was refused with acknowledge 2 though AUTO was off, the same command accepted on the next try. The block was sent whole at 19200 baud. A test on 2026-12-09 toggled the timebase repeatedly: sent whole, 38 of 40 were accepted (the two refused took 5.2 s and 14.6 s instead of 2.4 s, and the next reply began with a stray XON); at 1200 baud 40 of 40; sent in 16-byte pieces with a 10 ms gap at 19200, 60 of 60 (2.7 s each) with the meter idle; on 2026-12-10, with the meter busy acquiring (50 µs/div, live signal), 16-byte pieces were corrupted in transit (checksum error 16384, or no acknowledge and a stray XON) and about 8 of 17 writes failed, while 4-byte pieces took 17 of 17 at about 10 s per set and 1-byte pieces 17 of 17 at about 18 s. MetriDeck now sends the block in 4-byte pieces (same gap). A refused edited setup leaves the meter unchanged (`QS` diff), and a write still re-reads and retries once.
- **Dependent nodes.** Node 81's last byte changes 00 → 44 after a range write, and node 107's number changed from 80 µs to 100 µs by itself at 5 ms/div and slower. Neither was written; read-back checks ignore them, with 130 (closing node, changes on every `PS`) and 140 (menu state).
- **Hardware test, 2026-12-10.** `tests/hardware/test_hw_fluke_set.py` on the 199C (COM6, 19200 baud, 4-byte `PS` pieces, the meter acquiring a live square wave at 50 µs/div): 13 passed, 2 skipped, 0 failed in 5 min 45 s. Every writable setting was set to a neighbouring verified value, read back, set back, and the whole setup compared with the one saved at the start; the meter was left byte-identical to it. The two skips were the meter's state, as designed: `B` off was refused because Reading 1 uses input B, and the trigger level was +1.58 div as found (395 counts, set by the front panel), which is off the 0.04-div grid the driver writes, so the case wrote nothing. Before the 4-byte change, two runs on 16-byte pieces stopped after one or two settings (a lost acknowledge, then acknowledge 2); the test's restore left the meter as found both times.
- `QS 1`–`QS 15` (stored setups) were refused with "invalid number of parameters" on 2026-12-08, though `QS 1` and `QS 15` answered on 2026-12-05. Not investigated; `SS` and `RS` worked. The acknowledge code was not recorded (MetriDeck assumes 2, error word 32). Because registers that held setups were refused this way, MetriDeck takes error word 32 as "the meter would not show it", never as "empty": the memory list shows such a register as *not shown by the meter*, and the AUTO way out recalls it anyway. Only acknowledge 2 with error word 0 (bench-verified on the 123) means empty. On 2026-12-14 `QS 1`–`QS 14` were refused the same way, and `QS 15` answered with the live setup (above).
- **Recall & capture (desktop app).** `RS` does not hold the 199C's display (`IS` showed no HOLD after `RS 1`, 2026-12-05), so the traces saved after a recall are what the meter acquires under the recalled setup, not a waveform stored with the register; the saved settings say so ("Fluke capture"). The setup the meter had is backed up before `RS`, like a settings write's. Asked for A+B, it captures the inputs the recalled setup has on: the 199C refused `QW 20` with B off (2026-12-14). A capture that fails after the recall says the meter now has the recalled setup and where the backup is. The 123's `RS` has no hardware test, and its profile assumes it does not hold either.
- **Reading writes, mostly not yet bench-run.** The Reading 1 / 2 row below was read off front-panel changes (`tools/map_fluke_setup.py watch`). One write from a PC has run on the meter (2026-12-14, above): R1 → A · Hz with R2 off, so Hz's sub-options and one slot on alone are confirmed. Not yet run: a `PS` of node 52 (Reading 2), of source B, or of the other kinds. The desktop app's tiles send these writes; each saves a backup first and reads the setup back, and a write after which the meter reads back in full AUTO (how it takes an invalid setup) is reported as such, naming the backup. Run them on the bench before relying on them.

#### Bench run, 2026-12-29 (`v0.5.2`)

- **As found:** scope view with AUTO on, node 115 = `10` (a fourth value seen in AUTO, besides `1f`, `1b` and `18`). `set_settings()` was refused, with nothing changed.
- **Way out from Python:** `set_settings(..., auto_off_register=15)` recalled register 15, then wrote the timebase with AUTO off. Only nodes 111 and 115 changed, and the dependent nodes 107 and 130.
- **Fall into full AUTO is noticed:** an invalid timebase (10 s/div) was put into the block on its way to the meter, twice. The meter acknowledged it and read back 115 = `1f`, and `set_settings()` raised `SetReadbackError` of AUTO, naming the backup.
- **No false alarm:** `test_hw_fluke_set.py` 15 passed, 1 skipped (`B` off, as Reading 1 uses input B), `test_hw_199c.py` and `test_hw_199c_depth.py` passed.
- **Left as found:** the first backup was loaded again and AUTO was on. Every node matched except the ones that change by themselves (81, 130, 140).

### The settings

| Setting | Node | Encoding | Verified |
| --- | --- | --- | --- |
| Input on | 10 (A), 20 (B), byte 0 | bit 0x80 = on | B on (front panel). B off by write is accepted only when no reading uses input B: with reading 1 on B it fell into full AUTO, with reading 1 moved to A in the same setup it was taken. **A off is invalid** (full AUTO). |
| Coupling | 10 / 20, byte 0 | bit 0x40 = AC, clear = DC | A and B, *screen* ("A~50mV" vs "A=50mV"). The meter itself set A back to DC when the owner switched readings on. |
| Probe | 11 (A), 21 (B) | code | A, *screen* (V/div shown at a fixed range node): voltage 02 1:1, 03 10:1, 10 20:1, 04 100:1, 11 200:1, 05 1000:1; current 15 100 V/A, 14 10 V/A, 0b 1 V/A, 0c 400 mV/A, 0a 100 mV/A, 09 10 mV/A, 08 1 mV/A, 13 0.1 mV/A; temperature 0e 1 mV/°C, 0f 1 mV/°F (0e also moved position and trigger level). Invalid: 00, 01, 06, 07, 0d, 12, 16–20. B, *screen* on 2026-12-11: 02 1:1, 03 10:1, 10 20:1, 04 100:1, 11 200:1, 05 1000:1 (B's V/div read 200 mV, 2 V, 4 V, 20 V, 40 V, 200 V at one range node). |
| Range | 14 (A), 24 (B) | 5-byte number = 0.8 × V/div **at 10:1**, so 8 × the V/div shown at 1:1; the number does not change with the probe | A and B 20 mV … 1 kV per div at 10:1 (2 mV … 100 V at 1:1) in 1-2-5 steps, A *screen*. 10 mV and 2 kV are invalid. |
| Position | 13 (A), 23 (B) | 2-byte signed, 250 per division (one front-panel press = 10) | A −1000 … +1000 (±4 div), *screen* (marker 10 px per 100, grid 25 px per div); B −1000, −500, 0, +100, +500, +1000, *screen* on 2026-12-11 (B's marker moved with each). ±1500 is invalid. A written position does not move the trigger level; the front panel does. |
| Timebase | 111 | 5-byte number = 12 × s/div (seconds per screen) | 5 ns … 5 s per div in 1-2-5 steps, *screen* at 5 ns, 5 s, 50 µs. 2 ns and 10 s are invalid. |
| Trigger source | 102 | 00 A, 01 B, 02 Ext | All three, *screen* ("Trig: Ext"). |
| Trigger slope | 109 | 80 rising, 00 falling | Front panel, and both written and read back. |
| Trigger mode | 105, byte 0 | 00 free run, 01 on trigger, 02 single shot | Front panel; free run and on trigger also written and read back (single shot not written). Single shot also sets 114 = 80 (HOLD) and 107 byte 1 02 → 01, and moved the trigger level; going back clears them. |
| Trigger level | 103 | 2-byte signed, 250 per division from the source trace's zero | −1000 … +1000, *screen* (+250 = one division above A's zero). |
| Trigger position | 113 | 5-byte number, seconds; negative moves the trigger point right (more pre-trigger) | At 50 µs/div: −12 div (−600 µs) … +1000 div (+50 ms), *screen*. −13 div and +10000 div are invalid. **The limit is in divisions of the present timebase:** −44 µs at 2 µs/div (−22 div) is invalid. A timebase change has to bring 113 into range in the same setup. |
| Reading 1 / 2 | 51 / 52 | byte 0 bit 0x80 = on; byte 1 source (01 A, 02 B); byte 2 kind; bytes 3–4 sub-options | Front panel: kinds 03 V AC+DC rms, 02 V AC, 20 V AC PWM, 04 V peak-to-peak, 0b Hz (sub-options 0a 08; the others 01 01). Rise time is a cursor reading: node 55 = 01 turns cursors on, node 70 changes, and the readings turn off. Other kinds not mapped. **Written from a PC: R1 A · Hz only** (2026-12-14; see "Reading writes, mostly not yet bench-run" above). |
| AUTO | 115 | 00 off, 1f full AUTO, 1b, 18 and 10 seen in AUTO | Not written on its own: the desktop app writes 00 only after an `RS 15` that turned AUTO off (see above). `IS` bit 8 (AutoRanging) follows it: 14536 with 115 = `1b`, 14528 after `RS 15` set it to `00` (2026-12-14). |

## 199C-7. Capture depth and Replay (bench 2026-12-17)

Same meter, COM6, through the MetriDeck service. A carried a ~60 Hz sine (about 8 V p-p), B the 0-5 V 1 kHz square, both 2 V/div at 10:1. AUTO was left each time by the desktop app's way out (`RS 15` + `AT`, then `PS` with node 115 = `00`), and the as-found setup was loaded back at the end. Recorded replies: `tests/fluke/fixtures/199c/` (the 2026-12-17 rows of its README), also in `sim_data/199c/`.

**Acquisition (node 35)** sets what `QW 10` / `QW 20` send:

| node 35 | front panel | `QW 10` / `QW 20` |
|---|---|---|
| `80` | glitch detect (as found; full AUTO sets it) | 300 unsigned 8-bit min/max pairs, format `0x41` |
| `00` | normal | signed 16-bit single samples, format `0x82`, markers 15232 / -15232 / -32767 |
| `40` | smooth | the same format and count as `00`; the admin `process` byte stayed 1 |

`PS` accepted `00` and `40` and both read back. `y_resolution` is 0.625 mV per count at 2 V/div (3,200 counts per division), against 80 mV with glitch detect; the steps the meter really takes are at least 4x finer than the 8-bit pairs.

**Samples per screen with glitch detect off** (12 divisions, free run):

| timebase | samples | spacing |
|---|---|---|
| 5 ns/div | 300 | 0.2 ns |
| 20 ns/div | 600 | 0.4 ns |
| 50 ns/div | 1,500 | 0.4 ns |
| 100 ns/div | 3,000 | 0.4 ns |
| 200 ns/div | 1,200 | 2 ns (three reads, both inputs) |
| 500 ns/div - 5 µs/div | 3,000 | 2 - 20 ns |
| 10 µs/div - 20 ms/div | 2,400 | 50 ns - 100 µs |
| 100 ms/div and slower | up to 2,400, usually fewer | 0.5 ms at 100 ms/div |

Not run: 10 ns, 20 µs, 100 µs, 2 ms, 10 ms, 50 ms/div. One input downloads in 0.5 s (300 pairs) to 3.4 s (3,000 samples, 6,072 B), about 1.8 kB/s, inside the link's 10 s reply deadline.

**Slow timebases send the sweep in progress.** At 100 ms/div three reads gave 813, 1,235 and 405 samples: `QW` returns only what the current sweep has drawn. At 500 ms, 1 s and 2 s/div the reads held about 4.5 s of their 6, 12 and 24 s screens. `HO` freezes the partial sweep: 645 samples on A and 652 on B from the same hold, stable on re-read; the held screen also shows the previous sweep beyond the sweep gap, which `QW` does not return. In "on trigger" mode `QW 20` once came back whole (2,400 samples, 1.2 s) while the sweep waited for a trigger. Single shot (node 105 = `02 00`) written by `PS` read back `01 00` (on trigger).

**Replay (`RP`).** `RP` answered `22,0` (screens held, index). `RP -1` and `RP -2` were acknowledged and set HOLD (`IS` bit 256); `QW 10` then sent the whole past screen (1.2 s at 100 ms/div, earlier stamps) as 300 8-bit pairs, **even with glitch detect off**. `AT` returned to live. Replay works as on the 190-202 but adds no points.

The buffer, probed the same evening (direct on COM6, AUTO off):
- **While live it grows** about a screen per sweep (3, 6, 8 screens a few seconds apart at 100 ms/div) up to 100 (full within seconds at 20 µs/div). **In Replay it stands still** (25 stayed 25 for 3 s).
- **The edge:** with 20 screens held, `RP -19` was taken and `RP -20` refused with acknowledge 2 ("not valid in the meter's present state"), the meter staying on -19. So with n held, the oldest is `-(n - 1)`: the desktop app's Replay row stops there. A full buffer's -99 was taken; the driver refuses -100 itself.
- **`AT` empties it:** the next `RP` answered `0,0` (at 100 ms/div), and `RP 0` on the empty buffer was refused with acknowledge 2. At 20 µs/div it had already refilled to 2 screens by the next `RP`.

**Hardware run, 2026-12-17:** `test_hw_199c_depth.py` passed (Acquisition normal written and read back, a whole 16-bit screen, `RP -1` a 300-pair past screen, the edge as above, `AT` restarting the buffer), and `test_hw_fluke_set.py` passed all 16 199C cases, the new Acquisition case among them. Bench state: AUTO left by `RS 15`, A and B at 2 V/div, 20 µs/div; the as-found setup (AUTO, 100 ns/div) was loaded back after, every decoded setting matching it.

**ScopeRecord (node 84 = `81`).** Not used by MetriDeck; recorded here as found.
- `PS` with node 84 = `81` was accepted at 1 s/div and 500 ms/div (readings off, node 113 = 0). At 200 ns, 100 ms and 200 ms/div the meter fell into full AUTO instead.
- It enters STOPPED (node 114 → `80`, `IS` HOLD bit). `AT` starts it, and **any** command stops it, `IS` included (unlike TrendPlot on this meter).
- The record is 30,000 8-bit min/max pairs (`0x41`) covering 12 divisions however long it ran (0.4 ms per pair at 1 s/div), and it rolls. Glitch detect off does not change it. `QW 10` and `QW 20` each send 30,000 pairs.
- Download: 60,069 B in 31.4 s per input, beyond the link's 10 s default (the service allows up to 120 s).

**Not available:** `QW 12`, `13`, `22`, `23` (envelope, reference) and `QW 30` (math) are acknowledge 2 in plain scope mode; `RS 1001` (the old reference's "Long Record/Replay memory") is acknowledge 2.

# Fluke 190-202 ScopeMeter (190 Series II, 2 channels)

Observed on one Fluke 190-202 with firmware `V11.46` (`ID`: `FLUKE 190-202;V11.46;2017-07-25;ENGLISH,FRENCH,SPANISH,PORTUGUESE,JAPANESE,KOREAN,CHINESE`) on 2026-12-15, over its isolated USB port (`USB\VID_0F7E&PID_9006`, bound to Windows 11 FTDI VCP `2.12.36.20` on `COM3`). Recorded replies are in [`tests/fluke/fixtures/190-202`](../tests/fluke/fixtures/190-202/) (also shipped in `sim_data/190-2ch/`). Other 2-channel 190 Series II models (`190-062`, `190-102`, `190-502`) share `PROFILE_190_II_2CH` (`fluke190-2ch`) as protocol-compatible; 4-channel models (`fluke190`) remain simulator-only (`addable=False`) until hardware-verified.

## 190-202-1. Windows 11 USB driver, link and speed

- **USB hardware ID:** `USB\VID_0F7E&PID_9006&REV_0400` (internal FTDI USB-to-serial chip with Fluke's custom VID/PID).
- **Windows 11 Memory Integrity (HVCI):** The legacy 2011 Microsoft Update Catalog Fluke driver (`2.08.14`) ships non-HVCI `ftdibus.sys`/`ftser2k.sys` (`NX_COMPAT=False`, RWX `INIT` section) and is blocked when Core Isolation / Memory Integrity is on. Binding the already-signed modern Windows 11 FTDI VCP driver (`2.12.36.20`, `ftdibus.inf` → **USB Serial Converter**, then `ftdiport.inf` → **USB Serial Port**) exposes a clean `COM` port with Memory Integrity enabled.
- **Fixed baud:** The USB VCP port ignores host baud rate (answered identically at `1200` and `115200` baud with no `PC` command; `open()` takes ~0.8 s, `capture("AB")` ~3.0 s).
- **`CV` answers `1993.0`**, contradicting the 2012 reference's omission of `CV` for the Series II.
- **`IS` words seen:** `30952` (on, reset occurred, triggered, replay buffer full, cal necessary, power adapter, battery, auto-ranging), `14568` (normal scope mode), `12524` (**TrendPlot recording**, bit 4), and `12776` (**in HOLD**, bit 8, after `QM` stopped the recording).

## 190-202-2. Waveforms, readings and full-color screenshots

- **Scope traces (`QW 10`, `QW 20`):** `#0 80 00 2f` (47-byte 190 admin block) + `#0 90 <4B len>` sample block:
  - Glitch Detect ON (`node 35 = 0x80`): **300** unsigned 8-bit min/max pairs (`0x41`, markers `247, 9, 0`, `669 B`, ~0.11 s/ch).
  - Glitch Detect OFF (`node 35 = 0x00` / `0x40`): **3,000** signed 16-bit samples (`0x82`) in front-panel `Normal`, or **10,000** signed 16-bit samples (`20,072 B`, ~1.23 s/ch) in front-panel `Full` (the `Fast/Normal/Full` preference lives outside the 84-node `QS` block and persists across `PS` edits).
  - **ScopeRecord mode (`QW 10`, `QW 20`):** **30,000** unsigned 8-bit min/max pairs per channel (`60,000` values, `60,069 B`, ~5.2 s for 1 ch, ~13.7 s for `AB` via `FlukeScopeMeter.capture("AB")`; format `0x41`, `trend=False`, e.g. `dx = 160 µs` = `6.25 kSa/s` across `4.8 s` total). `QS` differs from Scope mode by `n84 = 0x81`, `n114 = 0x80`, `n115 = 0x00`, `n51/52/56/57` readings off, and `n111 >= 400 ms/div`; switching Scope ↔ ScopeRecord via `PS` works in both directions, **noting that ScopeRecord enters/returns in the `STOPPED` (`HOLD`, `n114 = 0x80`) state and `AT` does not resume a stopped ScopeRecord** (unlike Scope HOLD).
  - While TrendPlot is off, `QW 11,S` returns ack 2; while TrendPlot is active/stopped, `QW 10,S` and `QW 20,S` return ack 2.
- **Four reading slots (`QM 11`, `QM 21`, `QM 31`, `QM 41`):** All four slots exist and answer on the 2-channel 190-202 (`QM 11,21,31,41` also answers in one query). Verified with `R1` = A V rms (`3.51 V`), `R2` = B V rms (`0.402 V`), `R3` = B V AC PWM (`0.008 V`), `R4` = A Vpp (`5.2 V`). When readings are turned off on the front panel, `QM` lists all four with `valid=0` and `QM 11..41` return ack 2.
- **Full-color `FBRLE2D` screenshots (`QP 0,12,B` and `QP 0,0`):** Both `QP 0,12,B` and `QP 0,0` on the 190-202 use the `#0` block-transfer protocol (`<total_bytes>,`, then host sends `0<CR>` per block until header bit `0x80` is set; 7 blocks, ~8 KB, ~2 s total) rather than monochrome Epson streaming. The reassembled payload is Fluke's 320×240 color `FBRLE2D` format:
  - Bytes `0..8`: `FBRLE2D\0` magic; bytes `8..15`: timestamp (`YYYY` BE16, `MM`, `DD`, `HH`, `MM`, `SS`); bytes `15..591`: `192 × 3` RGB palette (block 1 is always 591 bytes).
  - Bytes `591..`: 2D RLE stream (`< 0x80`: 1 literal pixel; `0xFF n`: copy `n + 2` pixels from 1 row above; `0xFE n`: copy `n + 2` pixels from 2 rows above; `0x80..0xFD n`: repeat color `op & 0x7F` for `n + 2` pixels).

## 190-202-3. TrendPlot and recording guard

- **Recording stops on `QM`/`QW` (`queries_stop_recording=True`):** Starting from `IS = 12524` (`Recording` bit 4 set), `IS` and `RT` left the recording running, whereas `QM` immediately moved `IS` to `12776` (`Recording` cleared, `Instrument in HOLD` set). MetriDeck therefore applies the same `RecordingWouldStop` guard and `trend_probe="is_recording"` as on the 199C.
- **TrendPlot traces (`QW 11`, `QW 21`, `QW 51`, `QW 61`):** All four reading slots record in TrendPlot as 139 signed 16-bit triplets of minimum, maximum and average, in this order (`0xE2`, `0.2 s/step`, markers `32767, -32767, -32768`): `QW 11` = `R1` (`0.01 V/count`), `QW 21` = `R2` (`0.001 V/count`), `QW 51` = `R3` (`0.001 V/count`), `QW 61` = `R4` (`0.1 V/count`). Contrary to the 2012 reference table (p. 41), `QW 31` and `QW 41` return ack 2 — the 190-202 uses `51` and `61` (matching scope traces `10/20/50/60` + 1).
- **First-step timestamp (`trend_stamp="start"`):** The admin stamp read `23:41:49`, and `23:41:49 + 139 × 0.2 s = 23:42:16.8`, matching `RT` (`23:42:16`) at the instant `QM` stopped the recording.

## 190-202-4. Setup (`QS`/`PS`) and remote control (verified on the bench, 2026-12-15)

- **`QS` / `QS 0`:** Returns a 643-byte, 84-node setup block; `QS 1`, `QS 15`, `QS 16`, `QS 30`, `QS 31` all return ack 2 (`qs_registers=None`). Inactive C/D nodes (`210..229`) are present in the block with channels off.
- **Fast whole-block USB `PS` (`fast_ps=True`):** Unlike the 199C's 19200-baud optical cable (which requires 4-byte paced chunks taking ~10 s), the 190-202's USB VCP port accepts the entire 643-byte `PS` block in a single write in ~0.58 s (>200 consecutive live writes with 0 link errors).
- **Direct AUTO exit (major difference from 199C):** AUTO (`node 115 = 0x73` in Scope, `0x33` in TrendPlot) does **not** block `PS`. Writing **`node 115 = 0x00`** in the edited setup switches `AUTO` → `MANUAL` directly in one `PS` block (no stored-register recall hack needed). Invalid or out-of-range edits are still acknowledged (`ack 0`) and cause the meter to fall back into full AUTO (`0x73`), which post-write readback detects immediately.
- **Dependent nodes:** `81`, `130` (timestamp string `Active\0MM/DD/YYYY\0HH:MM:SS\0`), and `140` change spontaneously across edits and are ignored on restore verification (`DEPENDENT_NODES_190`).
- **Remote commands verified live:**
  - `HO` (freezes display, sets `IS` bit 8 HOLD and `node 114 = 0x80`) and `AT` (releases HOLD / exits Replay back to live).
  - `GR` (locks keypad, sets `IS` bit 4? bit 16 Remote) and `GL` (unlocks keypad).
  - `AS` (Auto Set, restores `node 115 = 0x73`), `TA` (Trigger Acquisition, ack 0).
  - **`RP` (100-frame Replay buffer):** `RP` returns `<frames>,<index>` (e.g. `13,0` live); `RP <index>` (`-1`..`-99`) returns ack 0 only, enters Replay HOLD (`IS` bit 8), and selects that historical frame so `QW 10`/`QW 20`/`QP` download it; `AT` resumes live acquisition (`index 0`).
- **Hardware test results (2026-12-15, `COM3`):**
  - `tests/hardware/test_hw_190_202.py`: `test_hw_190_202_session` and `test_hw_190_202_remote_control_and_restore` both **PASSED** (verifying direct AUTO exit, 3000-sample 16-bit normal capture, 20 MHz BWL, dots display, 1-2-4 timebase, dual trigger slope, vertical cursors + live `QM 61..76` readouts, 4-slot `R1`–`R4` reading configuration including `off`, `RP` replay frame capture + `AT`, and byte-exact node-by-node restore).
  - `tests/hardware/test_hw_fluke_set.py` (`METRIDECK_HW_190_PORT=COM3`): **22 passed, 1 expected skip (`B` off refused while `R2`/`R3` use input B), 0 failed** across all writable settings in `WRITABLE_190` (`A/B coupling`, `A/B bandwidth`, `A/B probe`, `A/B range`, `A/B position`, `Timebase`, `Acquisition`, `Display`, `Trigger position`, `Trigger type`, `Trigger source`, `Trigger level`, `Trigger slope`, `Trigger mode`, `Cursors`, `Cursor source`, `Cursor readout`).
- **Bench run, 2026-12-29 (`COM3`, `v0.5.2`):** `set_dmm()` for all 11 functions, relative on and off, and all 8 current probes: every node read back as written. `exit_dmm()` came back to Scope from DMM and from `Meter (4-ch)`. A trigger position at 100 ms/div was refused before anything was sent. `test_hw_190_202.py`: 2 of 2 passed. The setup as found was loaded back and matched, apart from the dependent nodes.

### Verified 190-202 setup nodes (`setup_map_190.py`)

| Setting | Node | Encoding | Bench notes |
| --- | --- | --- | --- |
| Input on / coupling | `10` (A), `20` (B), byte 0 | `0x80` = on, `0x40` = AC (clear = DC) | `B` off refused when any enabled reading `R1`–`R4` uses B. `A` off is invalid (falls to AUTO). |
| Bandwidth limit | `10` (A), `20` (B), byte 1 | `0x00` Full, `0x01` `10 kHz`, `0x02` `20 MHz` | Verified on color screenshot (`BWL 10kHz`, `BWL 20MHz`). |
| Probe | `11` (A), `21` (B) | `02` 1:1, `03` 10:1, `10` 20:1, `04` 100:1, `11` 200:1, `05` 1000:1 | Same 16 voltage/current/temp codes as 199C. |
| Range | `14` (A), `24` (B) | 5-byte `0.8 × V/div` @ 10:1 | 15 1-2-5 steps (`20 mV/div`..`1 kV/div` @ 10:1). |
| Position | `13` (A), `23` (B) | 2-byte signed, 250 counts/div | `-1000..+1000` (`±4.00 div`). |
| Timebase | `111` | 5-byte `12 × s/div` | **1-2-4 ladder** (30 steps: `2 ns`..`4 s/div`; 1-2-5 values like `500 µs`, `50 ms`, `500 ms` are rejected/AUTO). Slow timebases `>= 40 ms/div` require `node 113 = 0`. |
| Acquisition | `35` | `0x80` glitch detect, `0x00` normal, `0x40` smooth | `0x80` gives 300 8-bit min/max pairs in `QW 10`; **`0x00` and `0x40` unlock full 16-bit samples: `3,000` pts/ch in front-panel `Normal` or `10,000` pts/ch (`20,072 B`, ~1.2 s/ch) in front-panel `Full`!** Note: the `Fast / Normal / Full` record-length preference is stored outside the 84-node `QS`/`PS` block, so setting `Full` once on the front panel persists across remote `PS` edits. |
| Display | `48` | `0x01` normal, `0x00` dots, `0x02..0x05` persistence (short/med/long/inf) | Visually verified (`dots`, `persistence`). |
| Trigger type | `100` | `0x00` edge, `0x01` video, `0x02` pulse width | Visually verified (`PAL / Trig: Line20`, `Trig: ⨅ >80.0µs`). |
| Trigger source | `102` | `0x00` A, `0x01` B, **`0x04` Ext** | Differs from 199C (`0x02`); `0x02`/`0x03` are C/D on 4-ch models. |
| Trigger level | `103` | 2-byte signed, 250 counts/div | `-1000..+1000` (`±4.00 div`); unavailable while source is `Ext`. |
| Trigger slope | `109` | `0x80` rising, `0x00` falling, **`0x40` dual** | Dual slope visually verified (`Trig: A ✕`). |
| Trigger mode | `105`, byte 0 | `0x00` free run, `0x01` on trigger (`0x02` single shot) | Preserves byte 1. |
| Trigger position | `113` | 5-byte signed seconds | `-12 div .. +1000 div`; clamped automatically on timebase edits. |
| Cursors | `70` (7 bytes), `71..74` | `b0 & 0x80` on, `b2` source (`00` A/`01` B), `b3` type (`01` vert/`02` horiz/`03` rise/`04` fall), `b5` readout (`00` T/`01` 1/T); `71..74` X/Y coords (`25 px/div`) | Exposes live cursor measurements on `QM 61, 62, 71..76` (`cursor_readings()`). |
| Reading 1–4 | `51, 52, 56, 57` | `80 <src> <kind> <sub3> <sub4>` (`b0 = 00` disables slot) | All 4 slots writable (`R1`–`R4`), 18 verified kinds: `V DC` (`01`), `V AC` (`02`), `V rms` (`03`), `V peak-to-peak` (`04`), `V peak max` (`05`), `V peak min` (`06`), `Duty cycle +` (`09`), `Duty cycle -` (`0a`), `Hz` (`0b`), `Pulse width +` (`0c`), `Pulse width -` (`0d`), `Phase` (`0e`), `VAR` (`11`), `VA` (`12`), `Watt` (`13`), `Power factor` (`18`), `V AC PWM` (`20`), `dB` (`21`). |
| View (read-only) | `40`, `43` | `40=01,43=00` Scope; `40=01,43=01` Meter (4-ch); `40=02` DMM | Decoded read-only: switching to `Meter (4-ch)` via `PS` mutates `R3`/`R4` to `V rms` in firmware, and `DMM` leaves Scope mode. |
| Dedicated DMM input | `40=02`, `60`, `63`, `64`, `66`, `67` | `n60`: `0x40` auto-range, `0x80` relative (`QM 19`); `n63`: meter probe (`02` 1:1, `0b` 1 V/A, `0e` °C, `0f` °F); `n64`: range (`00000005ff` for V/A/Temp, `00000c35ff` for Ω/Cont/Diode); `n66`: scale (`00 00 00` + `n67[3:5]`, must match `n67` or firmware falls back to AUTO); `n67`: 3-byte function prefix + 2-byte live auto-range scale; `n70` bit `0x80` (cursors) must be clear | All 11 DMM functions wired (`set_dmm()` / `dmm_reading()` / `exit_dmm()` and `fluke dmm functions\|set\|read\|exit`) and bench-verified live (`QM 11` source 5 = External, `QM 19` = Relative): `V DC` (`01010110ff`), `V AC` (`02010110ff`), `V AC+DC` (`03010110ff`), `A DC` (`01020210ff`), `A AC` (`02020210ff`), `A AC+DC` (`03020210ff`), `Temp C` (`010c0610ff`), `Temp F` (`010d0610ff`), `Ohms` (`0103030103`), `Continuity` (`1003030103`), `Diode` (`0f01010103`). Capacitance is not supported (`0000010103`). |
| AUTO | `115` | `0x00` MANUAL, `0x73` Scope AUTO, `0x33` TrendPlot AUTO | Cleared automatically to `0x00` on `set_settings` / `configure_reading`. |
| Not yet sent | — | `SS`/`RS`, `DS`, `RI`, `GD`/`SO`, `CM` | `CM` stays blocked (`has_clear_memory=False`). |

# FNIRSI LC1020E with OpenLCR v1.1.2

Checked over USB on 2026-12-28, with the same steps on `v1.0.0` just before the update.

- **Every command MetriDeck uses is still there and answers in the same form.** New are `HELP?` (all commands in one line) and `SYST:UART?` (`115200,0,0,0`). `v1.0.0` answers both with `ERR -113,undefined command`.
- **The update kept the measurement settings and the calibration:** `CAL:DUMP?` gave the same 4096 bytes. Its first line has changed from `##OLCR-CALDUMP-BEGIN 0807F000##` to `##OLCR-CALDUMP-BEGIN##`. The last one is still `##OLCR-CALDUMP-END##`.
- **States seen:** `stable`, `settling`, `charging`, `open` and `short`. Only `stable` is a reading: while a 929 µF capacitor was charging, the meter reported 9.5 F (`v1.0.0`) and 9.9 F (`v1.1.2`).
- **`BIAS AUTO`** starts with the bias off, and turns it on once it has seen a capacitor above `BIAS:FROM?`. A level of 0.6 V then drops to 0.3 V. With a 9.9 kOhm resistor or a 43 nF capacitor the bias stays off. `LEV 0.6` with the bias on is refused: `-221,0.6 V is not available with bias`.
- **`MEAS:STAB? 3000` with nothing connected** answers after the 3 s, with the open reading.
- **`STREAM 1`** sends the header line first, and then rows that can arrive between two commands. No reply was lost or broken in 119 questions.
- **Not seen:** `--` for an ESR too small to measure, and the state `overload`.
