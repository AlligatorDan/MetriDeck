#!/usr/bin/env python3
"""For the check of MetriDeck on a Raspberry Pi only: an example, not a program that MetriDeck supports.

GPIO17: an LED (with its resistor) to ground. GPIO27: a wire to ground is "lid closed". It answers on TCP port 5020, to
anybody who can reach it: only for a network you trust."""
import argparse
import select
import socket
import time

SAFE = {"K1": 0, "FAN": 100}                    # the safe values are also in the description file


def real_pins():
    from gpiozero import LED, Button            # Lite: sudo apt install python3-gpiozero

    led, lid = LED(17), Button(27, pull_up=True)
    return led.on, led.off, lambda: lid.is_pressed


class Board:
    def __init__(self, led_on, led_off, lid_is_closed):
        self.led_on, self.led_off, self.lid_is_closed = led_on, led_off, lid_is_closed
        self.outputs, self.alive_until = dict(SAFE), None

    def set(self, **outputs):
        before = self.outputs["K1"]
        self.outputs.update(outputs)            # (FAN is only a number here: nothing is connected to it)
        if self.outputs["K1"] != before:
            (self.led_on if self.outputs["K1"] else self.led_off)()

    def look_at_the_time(self):
        if self.alive_until is not None and time.monotonic() > self.alive_until:
            self.alive_until = None             # nobody there any more: safe, and wait
            self.set(**SAFE)

    def answer(self, line):
        self.look_at_the_time()                 # (the command may have waited here for long)
        name, _, value = line.partition(" ")
        number = int(value) if value.isdecimal() else -1
        if line == "ID?":
            return "pi-text"
        if line == "STATUS?":
            return "K1={K1} FAN={FAN} T=24.6 LID={lid}".format(lid=0 if self.lid_is_closed() else 1, **self.outputs)
        if name == "ALIVE" and number > 0:
            self.alive_until = time.monotonic() + number / 1000
        elif (name == "K1" and number in (0, 1)) or (name == "FAN" and 0 <= number <= 100):
            if number != SAFE[name] and self.alive_until is None:
                return "ERR ALIVE has to come first"        # nothing would switch it off again
            self.set(**{name: number})
        else:
            return "ERR unknown command"
        return "OK"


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
                if not data:
                    raise ConnectionError
                *lines, rest = (rest + data).split(b"\n")
                for line in lines:
                    connection.sendall(board.answer(line.decode("ascii", "replace").strip()).encode() + b"\n")
        except OSError:
            if connection:
                connection.close()
            connection = None


if __name__ == "__main__":
    options = argparse.ArgumentParser(description=__doc__)
    options.add_argument("--host", default="0.0.0.0")
    options.add_argument("--port", type=int, default=5020)
    options.add_argument("--simulate-pins", action="store_true", help="print what the LED does, on any computer")
    given = options.parse_args()
    server = socket.create_server((given.host, given.port))
    print("listening on %s:%d" % server.getsockname()[:2], flush=True)
    serve(server, Board(*((lambda: print("LED on"), lambda: print("LED off"), lambda: True) if given.simulate_pins
                          else real_pins())))
