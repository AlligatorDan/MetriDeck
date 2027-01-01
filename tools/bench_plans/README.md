# Test plans to check test plans with

Plans for the first runs on real instruments, B1 to B10 of the [design](../../docs/superpowers/specs/2027-01-01-test-plans-on-real-instruments-design.md#on-the-bench-with-the-owner). They switch only the generator of a Hantek DSO2D15 and the LED of a [Nucleo with the test program](../io_boards/README.md). **No supply and no load is connected.**

## Before

- A BNC cable from the generator of the Hantek to CH1. Nothing else at the generator, except the filter for B3.
- One Fluke that shows a value, such as DC volts.
- For B5, B6 and B10: the Nucleo in the instrument list, here as `nucleo`, its LED at D7, and a wire from D2 to ground ("lid closed").
- For B3: the OpenLCR, a resistor of 1 kΩ and a capacitor of 100 nF.

In PowerShell, from this folder. The names after `--bind` are those of `metrideck instruments list`:

```powershell
$hantek = "--bind", "gen=hantek", "--bind", "scope=hantek"
```

Look for mistakes first: each command with `--check` at its end opens and switches nothing.

## The runs

| # | Do | Has to happen | Result |
| --- | --- | --- | --- |
| B1 | `metrideck run measure_only.yaml --bind scope=hantek --bind dmm=fluke199c` | No question. `DONE`. The scope is set as before. The capture is in the Library | |
| B2 | `metrideck run generator.yaml @hantek` | The question, then `PASS`. Generator off: look at its button | |
| B2 | `metrideck run generator_fails.yaml @hantek`, then `$LASTEXITCODE` | `FAIL`, 1. Generator off | |
| B3 | `metrideck run filter_parts.yaml --bind lcr=openlcr`, then build the filter and run `..\..\examples\rc_filter.yaml @hantek` | `PASS` if the corner is where the two parts say | |
| B4 | `metrideck run stop_me.yaml @hantek`, Ctrl-C in the first minute | `ABORTED` within about a second, 130. Generator off | |
| B4 | The same, Ctrl-C after the minute, during `no_trigger` | The same | |
| B5 | `metrideck run interlock.yaml --bind box=nucleo --bind gen=hantek`, then pull the wire at D2 | `TRIPPED`, `INTERLOCK_OPEN`. LED and generator off. The same command again is refused until `metrideck io rearm nucleo` | |
| B6 | The same, then pull the USB cable of the Nucleo | `TRIPPED`, lost contact. Generator off | |
| B7 | `stop_me.yaml`, then end this `python` or `metrideck` in the Task Manager, not the service | Generator off within seconds. The folder of the run has no `run.json` | |
| B8 | `stop_me.yaml`, then **Override** in MetriDeck's window | `ERROR`. Generator off | |
| B9 | `stop_me.yaml`, then pull the USB cable of the scope | `ERROR`, "may still be on", and it is. Switch it off at the scope | |
| B10 | `metrideck run half_an_hour.yaml --bind box=nucleo --bind scope=hantek --bind dmm=fluke199c`, with MetriDeck's window open | `PASS`. `longest_gap_s` of each guard in `run.json`, far below 10 s | |

`@hantek` passes the list from above to the command.
