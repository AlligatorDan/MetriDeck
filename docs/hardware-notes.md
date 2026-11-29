# Hantek DSO2D15 hardware quirks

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
  exactly 4096 points. The library's `Generator.upload_arb()` and `freescope-cli arb` enforce this
  (`freescope/arb.py`); the fake scope hangs on a wrong length too, so tests catch it.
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
