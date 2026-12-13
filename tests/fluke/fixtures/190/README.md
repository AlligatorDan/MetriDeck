# Fluke 190 Series II waveform fixtures

Hand-encoded `QW` replies for a Fluke 190 Series II, built byte by byte from Appendix F ("Waveform
Data", pages 66-68) and the field widths of the syntax conventions (page 12) of the *Remote control
and programming reference for the FLUKE 190 family of ScopeMeter test tools* (2012). They were not
produced by `metrideck.instruments.fluke.codec`, so the codec is tested against the manual rather
than against itself.

Both files are one whole reply: what follows the `0<cr>` acknowledge.

```
<trace_admin>   = #0 <block_header> <block_length(2 bytes)> <47 bytes> <check_sum>
<trace_samples> = #0 <block_header> <block_length(4 bytes)> <n bytes>  <check_sum>
```

The administration block's 47 bytes, in order (Appendix F, and Appendix G's interpreter, pages
72-75, which gives the widths):

| bytes | field |
|---|---|
| 1 | `<trace_result>`: bit 0 acquisition, bit 1 TrendPlot, bit 2 envelope, bit 3 reference, bit 4 mathematics |
| 1 | `<y_unit>` (1 = Volt) |
| 1 | `<x_unit>` (7 = seconds) |
| 2 | `<y_divisions>` |
| 2 | `<x_divisions>` |
| 3 | `<y_scale>` |
| 3 | `<x_scale>` |
| 1 | `<y_step>` |
| 1 | `<x_step>` |
| 3 | `<y_zero>` |
| 3 | `<x_zero>` |
| 3 | `<y_resolution>` |
| 3 | `<x_resolution>` |
| 3 | `<y_at_0>` |
| 3 | `<x_at_0>` |
| 8 | `<date_stamp>` as digits: `YYYYMMDD` |
| 6 | `<time_stamp>` as digits: `HHMMSS` |

A `<float>` is a 2-byte signed mantissa (most significant byte first) and a 1-byte signed exponent:
`mantissa x 10 ** exponent`.

The sample block's fields: `<sample_format>` (1 byte: bit 7 signed, bits 6-4 the combination, bits
2-0 the width of one value), then `<overload>`, `<underload>` and `<invalid>` at that width, then
`<nbr_of_samples>` as 2 bytes, then that many steps - one sample for `000`, a min/max pair for `100`,
a min/max/average triplet for `110`, and for `111` a pair, or a triplet when the request was for a
TrendPlot trace (Appendix G, p. 76) - then the checksum byte: the sum of everything after the length.

## `qw10_scope.bin` - input A's scope trace (`QW 10`)

Administration: `trace_result` 1 (a direct acquisition), V against s, 8 x 10 divisions, y_scale
1.0 V/division, x_scale 100 us/division, steps 1 and 1, `y_zero` 0 V, `x_zero` -200 us (the first
sample lies 200 us before the trigger), y_resolution 1 mV, x_resolution 20 us, `y_at_0` -0.4 V,
`x_at_0` 0, stamped 2012-03-14 10:11:12. Block header 144, the value Appendix F gives for an
administration block.

Samples: format `0x82` - 16-bit signed single samples, which is what page 41 says a Series II sends
for a scope trace with `waveform options = normal`. Markers: overload 14000, underload -14000,
invalid -32768. Count 5, values `0, 1000, -1000, 5000, -5000`, so at 1 mV per least significant bit
the trace is `0.0, 1.0, -1.0, 5.0, -5.0` volts. Block header 129, the value Appendix F gives for a
sample block.

## `qw11_trend.bin` - input A's TrendPlot record (`QW 11`)

Administration: `trace_result` 2 (the TrendPlot bit), V against s, 8 x 10 divisions, y_scale
1.0 V/division, x_scale 10 ms/division, steps 1 and 1, `y_zero` and `x_zero` 0, y_resolution 1 mV,
x_resolution 1 ms per step, `y_at_0` -0.4 V, `x_at_0` 0, stamped 2012-03-14 10:11:12.

Samples: format `0xE2` - 16-bit signed `110` triplets, which page 41 says a Series II sends in
TrendPlot mode ("min/max/average data in 16-bit values"). Markers as above. Count 3 steps, written
in the order Appendix F names the combination and Appendix G's interpreter reads it: minimum,
maximum, average (pp. 68, 76).

| step | minimum | maximum | average |
|---|---|---|---|
| 1 | -2000 (-2.0 V) | 3000 (3.0 V) | 500 (0.5 V) |
| 2 | -1000 (-1.0 V) | 1000 (1.0 V) | 0 |
| 3 | -32768 (invalid) | -32768 (invalid) | -32768 (invalid) |

Step 3 is the invalid marker: a step the meter has not filled.

The order of the three values inside a step is not something MetriDeck has to guess right: `trend()`
takes a step's minimum and maximum as its smallest and largest value, and an average always lies
between them, so the same numbers come out either way. The reference is not consistent about the
order - Appendix F names the combination "Min/Max/Average trace samples" and Appendix G's own
interpreter reads it that way (pp. 68, 76), while the note on `<nbr_of_samples>` in the same
appendix counts "Min/Average/Max sample triplets" (p. 68). These fixtures write the first of the
two, which is what the simulator sends as well.
