# Three boards to check MetriDeck with

Small programs for an Arduino Mega, an STM32 Nucleo and a Raspberry Pi Zero, with the description file of each. They were written for one purpose, the check of MetriDeck on real boards, and are **not** firmware that MetriDeck supports. The guide is [docs/guides/bench-io.md](../../docs/guides/bench-io.md).

| Board | Program | Description file |
| --- | --- | --- |
| Arduino Mega | `text_board/text_board.ino` | `mega-text.yaml` |
| STM32 Nucleo | the same | `nucleo-text.yaml` |
| Raspberry Pi Zero | `text_board.py` | `pi-text.yaml` |
| Arduino Mega as a Modbus module (RTU, on its USB cable) | `modbus_board/modbus_board.ino` | `mega-modbus.yaml` |
| Raspberry Pi Zero as a Modbus module (TCP) | `modbus_board.py` | `pi-modbus.yaml` |

## Wiring

| | Mega and Nucleo | Pi Zero |
| --- | --- | --- |
| LED with a resistor of 330 Ω to 1 kΩ, to ground (`dut_power`) | pin 7 (`D7`) | GPIO17 (pin 11), ground on pin 9 |
| Wire to ground: "lid closed"; without it "open" (`lid`) | pin 2 (`D2`) | GPIO27 (pin 13), ground on pin 14 |

`fan` is only a number in these programs, and `t_board` always reads 24.6. Nothing else is to be connected. The Modbus programs use the same pins, and also have `uptime`, the seconds since they started.

## Loading

- **Mega:** open the folder `text_board` in the Arduino IDE, choose *Arduino Mega or Mega 2560* and its port, and upload.
- **Nucleo:** the same, with the board package *STM32 MCU based boards* and *Nucleo-64* (or -32, -144) and the exact part number. Its serial port is the one of the ST-LINK. On a small Nucleo-32, D7 may not be connected to the chip as delivered: use another pin there and change `LED` in the sketch.
- **Pi Zero:** copy `text_board.py` to it and start it with `python3 text_board.py`. It needs `gpiozero`, which Raspberry Pi OS has; on the Lite version `sudo apt install python3-gpiozero`. It listens on port 5020, for everybody on the network.

The sketches compile with these board packages: *Arduino AVR Boards* 1.8.8 (both sketches, for the Mega) and *STM32 MCU based boards* 3.1.0 (`text_board`, for the Nucleo-F446RE). If the STM32 package reports a missing `stdlib.h` on Windows, its folder has too long a path.

Without a Pi, `python tools/io_boards/text_board.py --simulate-pins --host 127.0.0.1` runs on any computer and prints what the LED would do.

The Mega RTU profile waits two seconds after opening USB. Keep this delay so the bootloader can finish before the first request. The Modbus programs are loaded in the same way: the folder `modbus_board` on the Mega, and `python3 modbus_board.py` on the Pi, where it listens on port 5021.

## The check

Copy the `.yaml` files into the profile folder (`%APPDATA%\MetriDeck\profiles\`), then for each board:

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

Or in the desktop: **I/O**, **+ Add board…**, **From a file…**, then choose the `.yaml` file and the port. **Check board…** (in the head of the board) does the same as `io check`: tick `dut_power` and `fan`, click **Start** and watch the LED. **Copy result** gives rows for the guide's table.

Then, for the table at the end of the guide:

- **Service killed.** Switch the LED on (`metrideck io set mega dut_power on`), then end the service hard (in PowerShell: `Stop-Process -Force -Id (Get-Content "$env:LOCALAPPDATA\MetriDeck\service\service.json" | ConvertFrom-Json).pid`), not with `metrideck service --stop`, which makes everything safe first. The LED has to go off by itself, 1.5 to 2 s later (the last sign of life may be half a second old). **Watch it before the next `metrideck` command:** that one starts the service again, which opens the port and restarts the Mega.
- **Network interrupted (Pi).** Switch the LED on, then cut the network and not the power, on the Pi with `sudo sh -c 'nohup sh -c "ip link set wlan0 down; sleep 15; ip link set wlan0 up" >/dev/null 2>&1 &'`. (It goes on by itself when your own connection to the Pi breaks with it. If the Pi is not on Wi-Fi, `ip -brief address` shows the name to use for `wlan0`.) The LED has to go off after 1.5 to 2 s, and `metrideck io status pi` has to say that contact was lost, and later that everything is safe.
- **Unplugged (Mega and Nucleo).** They get their power from the USB cable, so the LED goes dark at once: this says nothing about the timer. What counts is what `metrideck io status mega` says before and after the cable is back. Note the COM number then: it may be another one.
- **The file of another board.** With the LED off, and after `metrideck service --stop`, as the service keeps the port otherwise: `metrideck io try tools/io_boards/mega-text.yaml` with the port of the Nucleo, and the other way round. It has to say that another board answers, and `ID?` is the only line with `>`.

## The check with Modbus

The same steps, with the other program loaded. The port of the Mega can belong to only one entry of the instrument list, so take the text board out first (`metrideck instruments remove mega`):

```bash
metrideck io try tools/io_boards/mega-modbus.yaml COM7
metrideck instruments add mega-modbus COM7 --id mega-module
metrideck io check mega-module dut_power=on fan=40

metrideck io try tools/io_boards/pi-modbus.yaml tcp://192.168.1.60:5021
metrideck instruments add pi-modbus --address tcp://192.168.1.60:5021 --id pi-module
metrideck io check pi-module dut_power=on fan=40
```

Then the service killed, the network interrupted and the cable pulled, as above. After the service was killed, the first `metrideck io status mega-module` may say `NO CONTACT`: opening the port restarts the Mega, and MetriDeck waits only 2 s for it then, because the timer of a module that does not answer must be able to run out. Ask again after 5 s. Then every output has to be at its safe value. If the first one always fails, write that down too, with the time that the Mega needs to start.

And two more. `io try` needs the port for itself, so run `metrideck service --stop` before them:

- **An address that does not exist.** In a copy of the file, change `register: 4` to `register: 5`, and `io try` it. It has to say `the module has no register 5 (illegal data address)`, with `83 02` in the reply.
- **Wrong settings.** `io try` a copy with `parity: none`, and one with `device_id: 2`. The Mega must not answer. (A Pi answers to any `device_id`, as devices with an address of their own do.)
