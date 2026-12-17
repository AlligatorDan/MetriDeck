# Fluke 199C fixtures: real replies

Every file here is a reply recorded from a real **Fluke 199C** (`FLUKE 199C;V08.04;2009-11-05;...`) on
2026-12-05 through its optical cable, by `tools/record_fluke190.py` and the bench probes of that day. Each file
is one whole reply as the meter sent it after its `0<cr>` acknowledge: nothing was edited. The full bench log is
the Plan 5 workspace's `199c/findings.md`.

Bench: input A on a 1 kHz, 2 V sine; input B on a 5 V, 1 kHz square; the meter input on a resistor.

| file | command | meter state |
|---|---|---|
| `id.bin` | `ID` | any |
| `qs_scope_200us.bin` | `QS` | scope mode: 200 us/div, A 500 mV/div, B 2 V/div, trigger on B, reading 1 = V rms (A), reading 2 = Hz (A), Connect-and-View AUTO |
| `qs_scope_1ms.bin` | `QS` | scope mode: 1 ms/div, A 1 V/div, B 5 V/div, trigger on A, reading 1 = V peak-to-peak (A), "1/2 AUTO" |
| `qs_meter.bin` | `QS` | meter mode, ohms |
| `qw10_scope.bin`, `qw20_scope.bin` | `QW 10`, `QW 20` | scope mode: A sine (500 mV/div), B square (2 V/div); 300 min/max pairs, format 0x41 |
| `qm_table_scope.bin` | `QM` | scope mode, readings on: slot 11 = A V rms, slot 21 = A Hz; 31, 41, 53-56, 61, 71 listed but invalid |
| `qm11_scope.bin`, `qm21_scope.bin` | `QM 11`, `QM 21` | as above: 0.699 V, 1.000 kHz |
| `qm_table_meter.bin` | `QM` | meter mode: slot 11 = source 3 (the meter input), unit 3 (ohm); slot 19 = the relative reading (off, invalid) |
| `qm11_meter.bin` | `QM 11` | meter mode: 727 ohm |
| `qm_table_trend.bin` | `QM` | TrendPlot: only slots 11 and 21 |
| `qw11_trend.bin`, `qw21_trend.bin` | `QW 11`, `QW 21` | TrendPlot of READING 1 (V rms) and READING 2 (Hz): 1825 steps of 0.2 s, signed 16-bit min/avg/max triplets (format 0xE2), trace_result 0x02 |
| `qw11_s_trend.bin` | `QW 11,S` | the same record's administration block only |
| `qp_scope.bin` | `QP 0,0` | the scope-mode screen: Epson graphics, 352-dot bands, a 320 x 240 picture |
| `01_Aprobe00_backup.fluke-setup.json` | `QS` | scope mode, AUTO off, 1:1 probes, 50 µs/div (copied from `tests/fluke/setup_map/199c/write-probe/`) |

## Depth and replay bench, 2026-12-17

Recorded through the MetriDeck service by the depth bench probe (`docs/hardware-notes.md` 199C-7). Bench: input A
on a ~60 Hz sine (about 8 V p-p), input B on a 0-5 V, 1 kHz square; A and B at 2 V/div with 10:1 probes; AUTO
off (node 115 = `00`). Each `QS` here is the setup read back after the step's `PS`.

| file | command | meter state |
|---|---|---|
| `qs_normal_200us.bin` | `QS` | 200 µs/div, acquisition normal (node 35 = `00`), free run |
| `qw10_normal_200us.bin`, `qw20_normal_200us.bin` | `QW 10`, `QW 20` | as above: 2,400 signed 16-bit samples each, format 0x82, 1 µs apart |
| `qw10_smooth_200us.bin` | `QW 10` | 200 µs/div, acquisition smooth (node 35 = `40`): 2,400 samples, format 0x82 |
| `qw10_normal_100ns.bin` | `QW 10` | 100 ns/div, normal: 3,000 samples, 0.4 ns apart |
| `qw10_normal_200ns.bin` | `QW 10` | 200 ns/div, normal: 1,200 samples, 2 ns apart |
| `qw10_normal_10us.bin` | `QW 10` | 10 µs/div, normal: 2,400 samples, 50 ns apart |
| `qs_normal_100ms.bin` | `QS` | 100 ms/div (screen 1.2 s), normal, free run |
| `qw10_partial_100ms.bin` | `QW 10` | as above, running: the sweep in progress, 813 of 2,400 samples (0.5 ms apart) |
| `qs_ontrigger_100ms.bin` | `QS` | 100 ms/div, normal, on trigger (single shot was written; the meter read back on trigger) |
| `qw10_held_100ms.bin`, `qw20_held_100ms.bin` | `QW 10`, `QW 20` | 100 ms/div, normal, after `HO`: the frozen partial sweep, 645 (A) and 652 (B) samples from the same hold |
| `qw10_replay_100ms.bin` | `QW 10` | 100 ms/div, normal, after `RP -1` (`RP` had answered `22,0`): the whole past screen as 300 min/max pairs, format 0x41, 4 ms apart |

Status words seen (`IS`, framing "190"): 12360 normal; 12364 = TrendPlot **recording** (bit 4); 12616 = in
HOLD (bit 256), not recording; 12488 = normal with bit 128 "Calibration necessary" (set once the clock was
set past the meter's calibration due date).

Facts these files carry that the code must respect:

- The TrendPlot stamp (`qw11_trend.bin`: 1995-01-01 00:27:26 on the meter's then-unset clock) marks the
  record's **first** step: stamp + 1825 x 0.2 s was the moment the download finished.
- In TrendPlot, `QW 11` and `QW 21` are the trends of reading 1 and reading 2, not of inputs A and B.
- While TrendPlot records, **any** `QM` or `QW` request puts the meter in HOLD and ends the recording.
  `ID`, `IS` and `RT` do not.
