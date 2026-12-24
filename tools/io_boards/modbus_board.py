#!/usr/bin/env python3
"""For the check of MetriDeck on a Raspberry Pi only: an example, not a program that MetriDeck supports.

A Modbus TCP module. GPIO17: an LED (with its resistor) to ground. GPIO27: a wire to ground is "lid closed". What stands
at which address is in pi-modbus.yaml. It answers on TCP port 5021, to anybody who can reach it: only for a network you
trust."""
import argparse
import select
import socket
import struct
import time

SAFE_FAN, TIMEOUT_S = 100, 2.0                  # the safe values and the timeout are also in the description file
WHO = 7102


def real_pins():
    from gpiozero import LED, Button            # Lite: sudo apt install python3-gpiozero

    led, lid = LED(17), Button(27, pull_up=True)
    return led.on, led.off, lambda: lid.is_pressed


class Board:
    def __init__(self, led_on, led_off, lid_is_closed):
        self.led_on, self.led_off, self.lid_is_closed = led_on, led_off, lid_is_closed
        self.k1, self.fan, self.started, self.last_message = 0, SAFE_FAN, time.monotonic(), None

    def set(self, k1, fan):
        before, self.k1, self.fan = self.k1, k1, fan        # (the fan is only a number: nothing is connected to it)
        if k1 != before:
            (self.led_on if k1 else self.led_off)()

    def look_at_the_time(self):
        if self.last_message is not None and time.monotonic() - self.last_message > TIMEOUT_S:
            self.last_message = None            # nobody there any more: safe, and wait
            self.set(0, SAFE_FAN)

    def stands(self, function):
        """What stands at each address, for the functions 1 to 4: coils, discrete inputs, registers, input registers."""
        seconds = int(time.monotonic() - self.started)      # (in two registers)
        return {1: {0: self.k1}, 2: {0: 0 if self.lid_is_closed() else 1}, 3: {4: self.fan, 100: WHO},
                4: {1: 246, 2: seconds >> 16, 3: seconds & 0xFFFF}}[function]

    def answer(self, asked):
        """Both without the number of the message and the device id."""
        self.look_at_the_time()                 # (the message may have waited here for long)
        self.last_message = time.monotonic()
        function = asked[0]

        def refused(number):                    # 1: function, 2: address, 3: value
            return bytes([function | 0x80, number])
        if not 1 <= function <= 6:
            return refused(1)
        if len(asked) != 5:
            return refused(3)
        address, value = struct.unpack(">HH", asked[1:])
        if function <= 4:
            stands = self.stands(function)
            if not 1 <= value <= 100:
                return refused(3)
            if any(at not in stands for at in range(address, address + value)):
                return refused(2)
            found = [stands[at] for at in range(address, address + value)]
            if function <= 2:
                data = sum(bit << n for n, bit in enumerate(found)).to_bytes((value + 7) // 8, "little")
            else:
                data = struct.pack(">%dH" % value, *found)
            return bytes([function, len(data)]) + data
        if address != (0 if function == 5 else 4):
            return refused(2)
        if value not in ((0, 0xFF00) if function == 5 else range(101)):
            return refused(3)
        self.set(*((int(value > 0), self.fan) if function == 5 else (self.k1, value)))
        return asked


def serve(listener, board):
    connection, rest = None, b""
    while True:
        ready = select.select([s for s in (listener, connection) if s], [], [], 0.02)[0]
        board.look_at_the_time()
        try:
            if listener in ready:               # the newest one counts: an old one may only look alive
                if connection:
                    connection.close()
                connection, rest = listener.accept()[0], b""
            elif connection in ready:
                data = connection.recv(1000)
                rest += data
                while len(rest) >= 6:
                    number, protocol, length = struct.unpack(">HHH", rest[:6])
                    if protocol != 0 or not 2 <= length <= 254:
                        raise ConnectionError   # that is no Modbus
                    if len(rest) < 6 + length:
                        break
                    device, asked, rest = rest[6], rest[7:6 + length], rest[6 + length:]
                    said = board.answer(asked)
                    connection.sendall(struct.pack(">HHHB", number, 0, 1 + len(said), device) + said)
                if not data:
                    raise ConnectionError
        except OSError:
            if connection:
                connection.close()
            connection = None


if __name__ == "__main__":
    options = argparse.ArgumentParser(description=__doc__)
    options.add_argument("--host", default="0.0.0.0")
    options.add_argument("--port", type=int, default=5021)
    options.add_argument("--simulate-pins", action="store_true", help="print what the LED does, on any computer")
    given = options.parse_args()
    server = socket.create_server((given.host, given.port))
    print("listening on %s:%d" % server.getsockname()[:2], flush=True)
    serve(server, Board(*((lambda: print("LED on"), lambda: print("LED off"), lambda: True) if given.simulate_pins
                          else real_pins())))
