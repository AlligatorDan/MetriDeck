"""What the **Demo script** button of the demo starts, as a program of its own. It uses the simulated supply and a relay of
the simulated fixture for a minute, so that somebody can see what the window does beside a script, wait for it, and stop it.

It is for the demo only: before it opens anything it looks whether the instruments of these names are those of the demo:
the supply at an address that no real instrument can have, the fixture with the description that only the demo has."""
from __future__ import annotations

import argparse
import contextlib
import sys
import time

from ..errors import DsoError
from ..instruments.registry import InstrumentConfig

SUPPLY = InstrumentConfig("spd3303x", "siglent-spd3303x", address="tcp://192.0.2.10:5025")
FIXTURE = InstrumentConfig("fixture", "demo-fixture", "COM12")
SECONDS = 60.0
_EVERY_S = 1.0


def command() -> list[str]:
    """What starts it, from this Python or in the packaged program."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "demo-script"]
    return [sys.executable, "-m", "metrideck.desk.demo_script"]


def _is_in_the_demo() -> bool:
    from ..service import launch

    endpoint = launch.find_service()
    status = (launch.fetch_status(endpoint, protocol=2) if endpoint is not None else None) or {}
    entries = [(status.get("instruments") or {}).get(config.id) or {} for config in (SUPPLY, FIXTURE)]
    return [(e.get("model"), e.get("port")) for e in entries] == [(c.model, c.endpoint) for c in (SUPPLY, FIXTURE)]


def _use_them(seconds: float) -> None:
    from metrideck import open_instrument

    # (if this ends badly, what it has switched on goes off: the supply first, then the relay)
    with open_instrument(FIXTURE) as fixture, open_instrument(SUPPLY) as psu:
        fixture.set("dut_power", "on")
        psu.apply_output("CH1", volts=5.0, amps=0.5, on=True)
        print("dut_power is on, and CH1 at 5 V, 0.5 A at most", flush=True)
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            time.sleep(_EVERY_S)
            reading = psu.read_output("CH1")
            if reading.output_on is False:
                print("CH1 is off: somebody has stopped this script, or switched it off", flush=True)
                with contextlib.suppress(DsoError):         # (whoever has stopped it may have the board by now)
                    fixture.set("dut_power", "off")
                return
            print(f"CH1: {reading.voltage_v or 0:.3f} V, {reading.current_a or 0:.3f} A", flush=True)
        psu.set_output("CH1", False)
        fixture.set("dut_power", "off")


def main(args: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="demo_script.py", description="The script of MetriDeck's demo.")
    parser.add_argument("--seconds", type=float, default=SECONDS, help="how long it uses them")
    seconds = parser.parse_args(args).seconds
    sys.argv[0] = "demo_script.py"                  # its name, also in the packaged program
    try:
        if not _is_in_the_demo():
            raise DsoError("this script is only for the demo of MetriDeck, which starts it by itself")
        _use_them(seconds)
    except DsoError as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
