# MetriDeck planned features

**MetriDeck** is an open-source Python bench automation suite for electronics test instrumentation (oscilloscopes, Fluke ScopeMeters, LCR meters, SCPI instrumentation, and bench fixtures). MetriDeck already supports capture, offline analysis, Excel reporting, and scripted tests. Future work focuses on making those workflows repeatable across boards and benches (see [metrideck-strategic-roadmap.md](metrideck-strategic-roadmap.md) for the full roadmap). These are proposed features with no release dates.

| Feature | What it would let you do |
| --- | --- |
| Acquisition presets | Save and reuse channel, trigger, timebase, and memory-depth settings. Preview changes before applying them, including any change to generator output. |
| The generator of the Hantek 2D handhelds | Control the generator of a 2D42 or 2D72 with hantek2xx2-fw. It first needs the rule that the generator goes off when a program dies. |
| Reference-trace overlays | Align a known-good trace with a new capture at the trigger, label each trace, and toggle them independently. Shares its alignment with the roadmap's mask testing (P4.3). |
| Shareable capture bundles | Move waveforms, notes, settings, and analysis results together. Keep existing NPZ captures readable. |
| Ready-made packages for I/O boards | Load matching firmware and a description file for common boards (Arduino, STM32, Raspberry Pi) instead of writing both yourself. |
| More in the I/O tab | Edit a description file inside MetriDeck, read a register over and over, scan a cable for modules, record and repeat a series of commands, or set the options of a single board. Until then: **Edit file** opens the file in your text editor, **Read** asks once, and options are given with `metrideck instruments add`. |
| Typed commands for supplies and loads | Send any SCPI command to a supply or load, as the terminal does for I/O boards. Until then only the queries of its profile, from Python. |
| Other protocols for I/O boards | Describe boards that speak a binary protocol other than Modbus. Until then: text or Modbus. |
| Keypress or footswitch for component batches | Record the next part without reaching for the mouse. |
| ScopeRecord on the Fluke 199C | Capture 30,000 min/max pairs per input at slow timebases. The meter stops recording at any command, so MetriDeck would have to leave it alone meanwhile ([bench notes](hardware-notes.md)). |
| Reusable pass/fail recipes | Define measurement limits and event checks once, run them in MetriDeck or from the CLI, and attach the capture as evidence. Part of the roadmap's test workflows (P4.1). |

Known gaps in what already works are listed in [known-issues.md](known-issues.md).
