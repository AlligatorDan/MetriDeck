"""Record real Fluke 190 Series II replies, to check the simulator's assumptions and as test data.

Standalone: needs pyserial only (no FreeScope imports), so it checks FreeScope's 190 decoding instead of
relying on it. The meter only ever receives the read-only queries ID IS ST QM QS QW QP RD RT, and ESC to
end an unfinished transfer. It never changes the meter's mode, setup, HOLD, clock or keypad (no AS AT CM
DS GD GL GR HO PC PS RI RP RS SO SS TA WD WT): the owner sets the meter up by hand.

    python tools/record_fluke190.py --list                                   # which COM port is the 190?
    python tools/record_fluke190.py --port COM7 --mode probe  --out DIR      # identity, status, readings
    python tools/record_fluke190.py --port COM7 --mode scope  --out DIR      # scope mode, A and B on
    python tools/record_fluke190.py --port COM7 --mode trend  --out DIR      # TrendPlot running
    python tools/record_fluke190.py --port COM7 --mode screen --out DIR      # QP 0,0 screen dump

Each .bin file is the reply payload after the `<ackn><CR>`, exactly as read. `summary.json` lists every
command with its acknowledge, payload length and the first bytes in hex; for QW replies it also notes each
`#0` block start, its header byte and the bytes that follow (to settle the block framing, ruling R6).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

ESC = b"\x1b"
XON = b"\x11"
CR = b"\r"
CHAR_GAP_S = 0.01        # paced like freescope's link: harmless on the 190's USB serial port
ACK_DEADLINE_S = 15.0    # first byte of the acknowledge
QUIET_S = 1.0            # a payload has ended after this long without a byte
SCREEN_QUIET_S = 3.0
PAYLOAD_DEADLINE_S = 120.0
ABORT_QUIET_S = 1.5

READ_ONLY = ("ID", "IS", "ST", "QM", "QS", "QW", "QP", "RD", "RT")
ACKS = {"0": "ok", "1": "syntax error", "2": "execution error", "3": "synchronization error",
        "4": "communication error", "5": "unknown"}

MODES: dict[str, tuple[str, ...]] = {
    # QM 31/41 on a two-channel meter answers whether readings 3 and 4 exist there (R5's assumption)
    "probe": ("ID", "IS", "ST", "RD", "RT", "QM", "QM 11", "QM 21", "QM 31", "QM 41", "ST"),
    "scope": ("ID", "IS", "QM", "QW 10,S", "QW 10", "QW 20,S", "QW 20", "QS", "ST"),
    "trend": ("ID", "IS", "QM", "QW 11,S", "QW 11", "QW 21", "QW 10,S", "ST"),
    "screen": ("ID", "QP 0,0", "ST"),
}


def _check_read_only(command: str) -> None:
    if command.split(" ")[0] not in READ_ONLY:
        raise SystemExit(f"refusing {command!r}: this recorder sends read-only queries only")


class Meter:
    def __init__(self, port: str, baud: int) -> None:
        import serial  # pyserial

        self.port = serial.Serial(port, baudrate=baud, bytesize=8, parity="N", stopbits=1,
                                  timeout=0.1, write_timeout=2, xonxoff=False, rtscts=False)

    def close(self) -> None:
        self.port.close()

    def _send(self, text: str) -> None:
        self.port.write(XON)
        for byte in text.encode("ascii") + CR:
            self.port.write(bytes([byte]))
            self.port.flush()
            time.sleep(CHAR_GAP_S)

    def _read_until_quiet(self, quiet_s: float, deadline_s: float) -> bytes:
        data = bytearray()
        start = last = time.monotonic()
        while True:
            chunk = self.port.read(4096)
            now = time.monotonic()
            if chunk:
                data += chunk
                last = now
            elif now - last >= quiet_s:
                return bytes(data)
            if now - start >= deadline_s:
                return bytes(data)

    def abort(self) -> None:
        """ESC ends an unfinished transfer; drain what the meter still sends."""
        self.port.write(XON + ESC)
        self.port.flush()
        self._read_until_quiet(ABORT_QUIET_S, 30.0)
        self.port.reset_input_buffer()

    def query(self, command: str) -> tuple[str, bytes]:
        """Send one read-only query; return (acknowledge digit, payload after `<ackn><CR>`)."""
        _check_read_only(command)
        self.port.reset_input_buffer()
        self._send(command)
        start = time.monotonic()
        head = b""
        while not head:
            head = self.port.read(1)
            if time.monotonic() - start > ACK_DEADLINE_S:
                return "timeout", b""
        rest = self.port.read(1)              # the CR after the acknowledge digit
        if rest != CR:
            # not the documented <ackn><CR>: keep everything for the record
            more = self._read_until_quiet(QUIET_S, PAYLOAD_DEADLINE_S)
            return "unframed", head + rest + more
        ack = head.decode("ascii", "replace")
        if ack != "0":
            return ack, b""
        quiet = SCREEN_QUIET_S if command.startswith("QP") else QUIET_S
        return ack, self._read_until_quiet(quiet, PAYLOAD_DEADLINE_S)


def _blocks(payload: bytes) -> list[dict]:
    """Every `#0` in a QW payload with its header byte and the next bytes, both length readings shown."""
    found, at = [], payload.find(b"#0")
    while at != -1 and len(found) < 8:
        after = payload[at + 2: at + 9]
        entry = {"offset": at, "header": after[0] if after else None, "next_hex": after.hex(" ")}
        if len(after) >= 3:
            entry["len16_after_header"] = int.from_bytes(after[1:3], "big")
        if len(after) >= 5:
            entry["len32_after_header"] = int.from_bytes(after[1:5], "big")
        found.append(entry)
        at = payload.find(b"#0", at + 2)
    return found


def _file_name(command: str) -> str:
    return command.lower().replace(" ", "_").replace(",", "_") + ".bin"


def record(meter: Meter, commands: tuple[str, ...], out: Path) -> list[dict]:
    out.mkdir(parents=True, exist_ok=True)
    summary = []
    for command in commands:
        started = time.monotonic()
        try:
            ack, payload = meter.query(command)
        except KeyboardInterrupt:
            meter.abort()
            raise
        entry = {"command": command, "ack": ack, "meaning": ACKS.get(ack, ack), "bytes": len(payload),
                 "seconds": round(time.monotonic() - started, 2), "head_hex": payload[:24].hex(" "),
                 "tail_hex": payload[-12:].hex(" ")}
        if payload and (command.startswith(("ID", "IS", "ST", "QM", "RD", "RT"))):
            entry["text"] = payload.decode("ascii", "replace").rstrip("\r")
        if command.startswith("QW") and payload:
            entry["blocks"] = _blocks(payload)
        if payload:
            (out / _file_name(command)).write_bytes(payload)
        summary.append(entry)
        shown = entry.get("text", f"{len(payload)} bytes, starts {entry['head_hex'][:35]}")
        print(f"{command:<10} ack {ack} ({entry['meaning']}): {shown}")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--list", action="store_true", help="list serial ports and exit")
    parser.add_argument("--port")
    parser.add_argument("--baud", type=int, default=1200,
                        help="host-side speed; the 190-II's USB port ignores it (p. 25)")
    parser.add_argument("--mode", choices=sorted(MODES), default="probe")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)

    if args.list:
        from serial.tools import list_ports

        for port in list_ports.comports():
            print(f"{port.device:<8} {port.description}  [{port.hwid}]")
        return 0
    if not args.port or not args.out:
        parser.error("--port and --out are needed to record")

    out = args.out / f"{args.mode}-{datetime.now():%Y%m%d-%H%M%S}"
    meter = Meter(args.port, args.baud)
    try:
        summary = record(meter, MODES[args.mode], out)
    finally:
        meter.close()
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"saved to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
