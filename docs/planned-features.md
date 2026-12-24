# MetriDeck planned features

**MetriDeck** is an open-source Python bench automation suite for electronics test instrumentation (oscilloscopes, Fluke ScopeMeters, LCR meters, SCPI instrumentation, and bench fixtures). MetriDeck already supports capture, offline analysis, Excel reporting, and scripted tests. Future work focuses on making those workflows repeatable across boards and benches (see [metrideck-strategic-roadmap.md](metrideck-strategic-roadmap.md) for the full roadmap). These are proposed features with no release dates.

| Feature | What it would let you do |
| --- | --- |
| Acquisition presets | Save and reuse channel, trigger, timebase, and memory-depth settings. Preview changes before applying them, including any change to generator output. |
| Reference-trace overlays | Align a known-good trace with a new capture at the trigger, label each trace, and toggle them independently. |
| Shareable capture bundles | Move waveforms, notes, settings, and analysis results together. Keep existing NPZ captures readable. |
| I/O tab in the desktop | See and switch the outputs, inputs, and actions of I/O boards in a tab of their own. Until then: the command line, Python, and `pytest`. |
| I/O boards in the Log | Record temperatures and switch states of an I/O board as columns of a log, and use them as triggers. |
| One Safe State button in the desktop | Do what `metrideck safe` does with one click: every supply, load, and I/O board. |
| Supply and load tab in the desktop | See and control all power supplies and electronic loads in one tab. Until then each has its panel in **Meters**. |
| Ready-made packages for I/O boards | Load matching firmware and a description file for common boards (Arduino, STM32, Raspberry Pi) instead of writing both yourself. |
| Other protocols for I/O boards | Describe boards that speak a binary protocol other than Modbus. Until then: text or Modbus. |
| Keypress or footswitch for component batches | Record the next part without reaching for the mouse. |
| ScopeRecord on the Fluke 199C | Capture 30,000 min/max pairs per input at slow timebases. The meter stops recording at any command, so MetriDeck would have to leave it alone meanwhile ([bench notes](hardware-notes.md)). |
| Reusable pass/fail recipes | Define measurement limits and event checks once, run them in MetriDeck or from the CLI, and attach the capture as evidence. |

Known gaps in what already works are listed in [known-issues.md](known-issues.md).
