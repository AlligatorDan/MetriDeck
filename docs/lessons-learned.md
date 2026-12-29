# Lessons from automating real instruments

> **MetriDeck** electronics test instrumentation notes — lessons from automating oscilloscopes and bench hardware.

Unless another instrument is named, these observations come from one Hantek DSO2D15 running firmware `3.0.0(230831.00)`. For command behavior, measured transfer times, and results that remain uncertain, see the [hardware quirks reference](hardware-notes.md).

## Verify settings by reading them back

A successful USB write can leave the previous value in place. An unsupported timebase step, for example, can be silently ignored. MetriDeck validates known ranges, reads settings back, and retries when appropriate. In automated tests, check the applied configuration before interpreting an out-of-range measurement as a board failure.

## Tell a fresh acquisition from a frozen frame

A stopped scope can return a valid waveform from an earlier acquisition. A recent download timestamp alone gives no evidence that the frame was acquired under the current settings. Leave the scope running for a fresh acquisition or stop it intentionally to inspect the retained frame. Saved captures record freshness when known, and reports label panel readings for reference. For a frozen frame, the recorded time is the download time, and voltage conversion uses the offsets read at download.

## Use the waveform metadata and check the signal

The scope's reported sample rate can lag a timebase or depth change. Use the sample rate stored with the waveform when computing timing, frequency, or FFT results. Some built-in measurements also return a placeholder that can resemble a real reading. Use a known signal to validate the measurement and inspect clipping and trigger status before trusting an automated verdict.

## Budget time for cancellation as well as transfer

On the tested unit, deep transfers averaged roughly 26 kB/s. A 400,000-point capture on two channels took about 30 seconds. Cancelling an active transfer can leave a cursor on the instrument, so MetriDeck may continue reading to finish recovery before the next acquisition. Wait for recovery to finish. Reopening USB did not reliably clear an abandoned transfer in bench testing.

## An acknowledged setup can still be thrown away

The Fluke 199C and 190-202 acknowledge a setup with an invalid value, and then switch to full AUTO with ranges of their own. The acknowledgement alone says nothing about that. MetriDeck saves the setup before it writes, reads the setup back afterwards, and names the backup if the meter is in AUTO.

## Share the instrument through the scope service

A single instrument has one USB command stream and one waveform cursor. The service coordinates capture and test clients so commands from different clients do not interleave during a capture. Close or release the current client before using a direct USB connection.

## Validate on the simulator and at the bench

The simulator makes capture, analysis, reporting, and recovery logic repeatable without hardware. Use it to check the workflow, then verify your actual signal path, sample rate, trigger mode, and recovery behavior on the model and firmware you intend to use. Keep scope observations tied to the tested firmware when documenting results.
