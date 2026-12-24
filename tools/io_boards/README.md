# Three boards to check MetriDeck with

Small programs for an Arduino Mega, an STM32 Nucleo and a Raspberry Pi Zero, with the description file of each. They were written for one purpose, the check of MetriDeck on real boards, and are **not** firmware that MetriDeck supports. The guide is [docs/guides/bench-io.md](../../docs/guides/bench-io.md).

| Board | Program | Description file |
| --- | --- | --- |
| Arduino Mega | `text_board/text_board.ino` | `mega-text.yaml` |
| STM32 Nucleo | the same | `nucleo-text.yaml` |
| Raspberry Pi Zero | `text_board.py` | `pi-text.yaml` |

## Wiring

| | Mega and Nucleo | Pi Zero |
| --- | --- | --- |
| LED with a resistor of 330 Ω to 1 kΩ, to ground (`dut_power`) | pin 7 (`D7`) | GPIO17 (pin 11), ground on pin 9 |
| Wire to ground: "lid closed"; without it "open" (`lid`) | pin 2 (`D2`) | GPIO27 (pin 13), ground on pin 14 |

`fan` is only a number in these programs, and `t_board` always reads 24.6. Nothing else is to be connected.

## Loading

- **Mega:** open the folder `text_board` in the Arduino IDE, choose *Arduino Mega or Mega 2560* and its port, and upload.
- **Nucleo:** the same, with the board package *STM32 MCU based boards* and *Nucleo-64* (or -32, -144) and the exact part number. Its serial port is the one of the ST-LINK. On a small Nucleo-32, D7 may not be connected to the chip as delivered: use another pin there and change `LED` in the sketch.
- **Pi Zero:** copy `text_board.py` to it and start it with `python3 text_board.py`. It needs `gpiozero`, which Raspberry Pi OS has; on the Lite version `sudo apt install python3-gpiozero`. It listens on port 5020, for everybody on the network.

Without a Pi, `python tools/io_boards/text_board.py --simulate-pins --host 127.0.0.1` runs on any computer and prints what the LED would do.

## The check

Copy the three `.yaml` files into the profile folder (`%APPDATA%\MetriDeck\profiles\`), then for each board:

```bash
metrideck io try tools/io_boards/mega-text.yaml COM7
metrideck instruments add mega-text COM7 --id mega
metrideck io status mega
metrideck io check mega dut_power=on fan=40
```

The Pi has an address instead of a port (put in its own):

```bash
metrideck io try tools/io_boards/pi-text.yaml tcp://192.168.1.60:5020
metrideck instruments add pi-text --address tcp://192.168.1.60:5020 --id pi
metrideck io status pi
metrideck io check pi dut_power=on fan=40
```

During the 4 s of silence in `io check` the LED has to go off.

Then, for the table at the end of the guide:

- **Service killed.** Switch the LED on (`metrideck io set mega dut_power on`), then end the service hard (in PowerShell: `Stop-Process -Force -Id (Get-Content "$env:LOCALAPPDATA\MetriDeck\service\service.json" | ConvertFrom-Json).pid`), not with `metrideck service --stop`, which makes everything safe first. The LED has to go off by itself, 1.5 to 2 s later (the last sign of life may be half a second old). **Watch it before the next `metrideck` command:** that one starts the service again, which opens the port and restarts the Mega.
- **Network interrupted (Pi).** Switch the LED on, then cut the network and not the power, on the Pi with `sudo sh -c 'ip link set wlan0 down; sleep 15; ip link set wlan0 up'`. The LED has to go off after 1.5 to 2 s, and `metrideck io status pi` has to say that contact was lost, and later that everything is safe.
- **Unplugged (Mega and Nucleo).** They get their power from the USB cable, so the LED goes dark at once: this says nothing about the timer. What counts is what `metrideck io status mega` says before and after the cable is back. Note the COM number then: it may be another one.
- **The file of another board.** With the LED off: `metrideck io try tools/io_boards/mega-text.yaml` with the port of the Nucleo, and the other way round. It has to say that another board answers, and `ID?` is the only line with `>`.
