# Fluke 190-202 recorded replies

Recorded on 2026-12-15 from one Fluke 190-202 ScopeMeter Series II (`FLUKE 190-202;V11.46;2017-07-25;ENGLISH,FRENCH,SPANISH,PORTUGUESE,JAPANESE,KOREAN,CHINESE`) over its USB port (`USB\VID_0F7E&PID_9006`, bound to Windows FTDI VCP `COM3`). Every file is the raw reply payload after the `0<CR>` acknowledge (for `qp_fbrle2d.bin`, the reassembled payload of the 7 `#0` blocks returned by `QP 0,12,B`).

| File | Command & meter state | Key facts |
| --- | --- | --- |
| `id.bin` | `ID` | `FLUKE 190-202;V11.46;2017-07-25;...` |
| `qm_table_scope.bin` | `QM` (scope mode, 4 readings on) | Slots 11 (A V rms), 21 (B V rms), 31 (B V AC PWM), 41 (A Vpp) |
| `qm11_scope.bin` .. `qm41_scope.bin` | `QM 11` .. `QM 41` | `3.51 V`, `0.402 V`, `0.008 V`, `5.2 V` |
| `qw10_scope.bin`, `qw20_scope.bin` | `QW 10`, `QW 20` (scope mode, A+B on) | `#0 80 00 2f` (47-byte admin) + `#0 90 00 00 02 5e` (300 unsigned 8-bit min/max pairs, `0x41`, markers `247, 9, 0`, 16 µs/step) |
| `qs_scope.bin` | `QS` (scope mode, 4 readings on) | 643 bytes, 84 nodes; A=2 V/div 10:1 DC, B=200 mV/div 10:1 DC −0.80 div, 400 µs/div, Trig A rising +1.96 div, nodes 51/52/56/57 = R1–R4 |
| `qp_fbrle2d.bin` | `QP 0,12,B` (scope mode) | 7998-byte `FBRLE2D` color screen dump (320×240 RGB, 192-entry palette, 2D-RLE) |
| `qm_table_trend.bin` | `QM` (TrendPlot recording — stopped recording!) | `IS` went `12524` (Recording) → `12776` (HOLD) |
| `qw11_s_trend.bin` | `QW 11,S` (TrendPlot) | 54-byte admin block, `result=2`, `stamp=2026-12-15 23:41:49` (first step) |
| `qw11_trend.bin`, `qw21_trend.bin`, `qw51_trend.bin`, `qw61_trend.bin` | `QW 11`, `QW 21`, `QW 51`, `QW 61` (TrendPlot) | 139 signed 16-bit min/avg/max triplets (`0xE2`), 0.2 s/step, markers `32767, -32767, -32768` for `R1`–`R4`; `QW 31`/`41` returned ack 2 |
| `qs_trend.bin` | `QS` (TrendPlot) | 643 bytes, 84 nodes |
