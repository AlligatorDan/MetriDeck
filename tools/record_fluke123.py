"""Record real Fluke 123 replies as simulator and test data.

Standalone: needs pyserial only (no FreeScope imports). The meter only ever receives the read-only
commands ID IS ST QM QS QW QP RD RT, PC for the baud switch (always back to 1200), and ESC to end an
unfinished transfer. It never changes the meter's mode, range, TrendPlot, setup, clock or keypad; the
owner does that by hand. The Hantek generator is driven through `freescope-cli` subprocesses, and its
settings are saved before the first change and restored afterwards (also on errors and Ctrl-C).

    python tools/record_fluke123.py --mode probe                     # which mode is the meter in?
    python tools/record_fluke123.py --mode scope      --out DIR      # meter in scope mode, A and B on
    python tools/record_fluke123.py --mode trend      --out DIR      # TrendPlot running (>= 60 s)
    python tools/record_fluke123.py --mode trend-long --out DIR      # TrendPlot running >= 20 min
    python tools/record_fluke123.py --mode sweep       --out DIR --from V --to V --bottom V
    python tools/record_fluke123.py --mode trend-sweep --out DIR --from V --to V --bottom V
    python tools/record_fluke123.py --mode gen-check                 # save/set/restore the generator

The sweeps step a DC level from inside a fixed meter range down across its lower edge. `--bottom` is
the voltage at the bottom of the meter's screen (from the owner's V/div and zero position).

Each .bin file is the reply payload after the `0<CR>` acknowledge, exactly as read.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

DEFAULT_BAUD = 1200
TRANSFER_BAUD = 19200
ESC = b"\x1b"
# The meter honours an XOFF from the host (one stray 0x13 silences it until XON), so every command and ESC goes
# after an XON, and a command goes out one byte at a time with a gap, as freescope.instruments.fluke.link does:
# sent whole at 19200 baud 7 to 10 % of commands were misheard, paced there were none in 600 (bench, 2026-11-30).
XON = b"\x11"
CHAR_GAP_S = 0.01        # asked for 10 ms; on Windows with Python 3.10 that lasts about 15 ms, the measured gap

QUIET_S = 1.0            # a payload has ended after this long without a byte
SCREEN_QUIET_S = 2.5     # QP pauses longer between bands
FIRST_BYTE_S = 15.0
PAYLOAD_DEADLINE_S = 90.0
ABORT_QUIET_S = 1.5      # after ESC: no byte for this long means an abandoned transfer has ended
ABORT_DEADLINE_S = 60.0  # and the whole abort, a screen dump included, is over by then

QM_FIELDS = (11, 12, 13, 14, 15, 16, 17, 18, 21, 22, 23, 24, 25, 26, 27, 28)
SCOPE_WAVEFORMS = (10, 11, 20, 21)
TREND_WAVEFORMS = (10, 20)
TREND_MODES = ("trend", "trend-long", "trend-sweep")
DC_LIMIT_V = 2.5         # the Hantek generator's offset limit
SWEEP_PATTERNS = {"sweep": ("qw11_sweep_*.bin", "qw10_sweep_*.bin"),
                  "trend-sweep": ("qw10_trend_sweep_*.bin",)}


def say(text: str) -> None:
    print(text, flush=True)


class RecorderError(Exception):
    pass


@contextlib.contextmanager
def no_ctrl_c():
    """Keep a second Ctrl-C from cutting off a restore."""
    old = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, old)


# ---- reply structure (checked before anything is written) ---------------------------------------

def split_blocks(payload: bytes) -> list[tuple[int, bytes]]:
    """QW framing: `#0` header length(2) data checksum, `,` between blocks, final CR."""
    blocks, i = [], 0
    while True:
        if payload[i:i + 2] != b"#0" or len(payload) < i + 5:
            raise RecorderError(f"waveform reply: no block header at byte {i}")
        header = payload[i + 2]
        length = int.from_bytes(payload[i + 3:i + 5], "big")
        data = payload[i + 5:i + 5 + length]
        checksum = payload[i + 5 + length:i + 6 + length]
        if len(data) != length or len(checksum) != 1:
            raise RecorderError("waveform reply is truncated")
        if sum(data) & 0xFF != checksum[0]:
            raise RecorderError(f"waveform reply: checksum mismatch in block {len(blocks)}")
        blocks.append((header, data))
        i += 6 + length
        if payload[i:i + 1] == b",":
            i += 1
        elif payload[i:] == b"\r":
            return blocks
        else:
            raise RecorderError(f"waveform reply: unexpected bytes after block {len(blocks) - 1}")


def check_setup(payload: bytes) -> dict:
    """QS framing: one `#0`, then nodes (0x20 or 0xA0, id, length(2), data, checksum); 0xA0 is last."""
    if payload[:2] != b"#0":
        raise RecorderError("setup reply does not start with #0")
    i, ids = 2, []
    while True:
        if len(payload) < i + 4 or payload[i] not in (0x20, 0xA0):
            raise RecorderError(f"setup reply: no node header at byte {i} (after {len(ids)} nodes)")
        header, node = payload[i], payload[i + 1]
        length = int.from_bytes(payload[i + 2:i + 4], "big")
        data = payload[i + 4:i + 4 + length]
        checksum = payload[i + 4 + length:i + 5 + length]
        if len(data) != length or len(checksum) != 1:
            raise RecorderError(f"setup reply truncated in node {node}")
        if sum(data) & 0xFF != checksum[0]:
            raise RecorderError(f"setup reply: checksum mismatch in node {node}")
        ids.append(node)
        i += 5 + length
        if header == 0xA0:
            break
    if payload[i:] != b"\r":
        raise RecorderError("setup reply does not end with CR after the last node")
    return {"nodes": len(ids), "node_ids": ids}


def check_screen(payload: bytes) -> dict:
    length, comma, body = payload.partition(b",")
    if not comma or not length.isdigit():
        raise RecorderError("screen reply does not start with the length and a comma")
    if b"\x0c\x1b@" not in body[-8:]:
        raise RecorderError("screen reply has no end-of-print footer (incomplete transfer)")
    return {"declared_length": int(length), "bytes_after_comma": len(body)}


def _decimal(raw: bytes) -> float:
    mantissa = int.from_bytes(raw[:2], "big", signed=True)
    exponent = int.from_bytes(raw[2:], "big", signed=True)
    return float(f"{mantissa}e{exponent}")


def read_samples(data: bytes) -> dict:
    """Sample block: format, overload/underload/invalid markers, count, then the values."""
    if not data:
        raise RecorderError("empty sample block")
    fmt = data[0]
    width = fmt & 7
    start = 3 + 3 * width
    if not width or len(data) < start:
        raise RecorderError(f"unsupported sample format byte 0x{fmt:02x}")
    signed, minmax = bool(fmt & 0x80), bool(fmt & 0x40)
    overload, underload, invalid = (int.from_bytes(data[1 + k * width:1 + (k + 1) * width], "big", signed=signed)
                                    for k in range(3))
    count = int.from_bytes(data[start - 2:start], "big")
    body = data[start:]
    if len(body) % width:
        raise RecorderError("sample block length is not a whole number of samples")
    values = [int.from_bytes(body[i:i + width], "big", signed=signed) for i in range(0, len(body), width)]
    if count and len(values) == 2 * count and minmax:
        count_means = "pairs"
    elif len(values) == count:
        count_means = "values"
    else:
        raise RecorderError(f"sample count {count} does not match {len(values)} values in the block")
    return {"format_byte": fmt, "signed": signed, "minmax": minmax, "width": width,
            "markers": {"overload": overload, "underload": underload, "invalid": invalid},
            "count_field": count, "count_means": count_means, "values": values}


def analyse_waveform(payload: bytes) -> tuple[dict, list[int]]:
    """(summary for the manifest, raw sample values). Needs an admin block and a samples block."""
    blocks = split_blocks(payload)
    if len(blocks) != 2:
        raise RecorderError(f"expected admin and sample blocks, got {len(blocks)} block(s)")
    (admin_header, admin), (samples_header, sample_data) = blocks
    if len(admin) < 17:
        raise RecorderError(f"administration block is only {len(admin)} bytes")
    samples = read_samples(sample_data)
    values = samples.pop("values")
    markers = samples["markers"]
    # A header can name 0 as a marker (underload or invalid) although 0 also occurs as data, so the
    # summaries never hide zeros; n_zero and the marker counts say how many there were.
    real = [v for v in values if v == 0 or v not in markers.values()]
    summary = {
        "block_headers": [admin_header, samples_header], "admin_bytes": len(admin),
        "trace_process": admin[0], "trace_result": admin[1], "coupling_byte": admin[2],
        "dc_coupled": bool(admin[2] & 0x80), "y_unit_code": admin[3], "x_unit_code": admin[4],
        "y_zero": _decimal(admin[5:8]), "x_zero": _decimal(admin[8:11]),
        "y_resolution": _decimal(admin[11:14]), "x_resolution": _decimal(admin[14:17]),
        "stamp": admin[17:].decode("ascii", errors="replace"),
        **samples,
        "n_values": len(values), "count_min": min(real, default=None), "count_max": max(real, default=None),
        "n_overload": values.count(markers["overload"]), "n_underload": values.count(markers["underload"]),
        "n_invalid": values.count(markers["invalid"]), "n_zero": values.count(0),
    }
    return summary, values


def trend_pairs(values: list[int], invalid: int) -> list[list[int]]:
    """The filled [min, max] pairs of a TrendPlot record (a pair that is all "invalid" is unfilled)."""
    return [[a, b] for a, b in zip(values[::2], values[1::2]) if not (a == invalid and b == invalid)]


# ---- the meter -----------------------------------------------------------------------------------

class Meter:
    def __init__(self, port: str):
        try:
            from serial import Serial
        except ImportError as e:
            raise RecorderError("this needs pyserial (pip install pyserial; the 'serial' package is not it)") from e
        # No xonxoff: waveform, setup and screen replies are binary and contain 0x11/0x13.
        self.port = Serial(port, DEFAULT_BAUD, timeout=3, write_timeout=1)
        self.dirty = False              # a command was sent and its reply not fully read
        self.screen_pending = False     # a QP was sent and its first payload byte has not come
        self.ack_unread = False         # a command was sent and its acknowledge has not been read
        self.identity = ""
        time.sleep(0.2)
        self.port.reset_input_buffer()

    def _drain(self, quiet_s: float = QUIET_S, limit_s: float = 30.0) -> int:
        start = last = time.monotonic()
        total = 0
        while time.monotonic() - last < quiet_s and time.monotonic() - start < limit_s:
            waiting = self.port.in_waiting
            if waiting:
                total += len(self.port.read(waiting))
                last = time.monotonic()
            else:
                time.sleep(0.02)
        return total

    def _write(self, data: bytes) -> None:
        """One byte at a time with a gap between them."""
        for i in range(len(data)):
            if i:
                time.sleep(CHAR_GAP_S)
            self.port.write(data[i:i + 1])      # no flush(): pySerial's has no timeout on Windows

    def abort(self) -> None:
        """ESC ends an unfinished transfer; then throw away whatever is still arriving. A real 123 ignores ESC
        during a waveform or screen transfer and sends it to the end, and a screen can be silent for up to
        FIRST_BYTE_S before its first byte, so that is waited for first. Everything is under one deadline."""
        deadline = time.monotonic() + ABORT_DEADLINE_S
        self.port.write(ESC + XON)
        time.sleep(0.2)
        if self.screen_pending:
            # An acknowledge that was not read comes first (two bytes), then the screen's first byte: the quiet
            # between them is not the end of the transfer.
            end = min(deadline, time.monotonic() + FIRST_BYTE_S)
            wanted = 3 if self.ack_unread else 1
            while wanted > 0 and time.monotonic() < end:
                waiting = self.port.in_waiting
                if waiting:
                    wanted -= len(self.port.read(min(waiting, wanted)))
                else:
                    time.sleep(0.02)
        self.ack_unread = False
        self._drain(ABORT_QUIET_S, max(0.0, deadline - time.monotonic()))
        self.port.reset_input_buffer()
        self.dirty = self.screen_pending = False

    def send(self, command: str, timeout_s: float = 5.0) -> int:
        """Send one command and return the acknowledge digit."""
        stray = self.port.in_waiting
        if stray:
            say(f"  note: {stray} stray byte(s) before {command}")
            self.port.reset_input_buffer()
        # A QP that is accepted starts a screen, so it is pending from the moment the command is sent: an
        # interrupt while its acknowledge is being read must not let abort() end the drain early.
        self.dirty, self.screen_pending, self.ack_unread = True, command.startswith("QP"), True
        self._write(XON + command.encode("ascii") + b"\r")
        self.port.timeout = timeout_s
        ack = self.port.read(2)
        self.ack_unread = False
        if len(ack) != 2 or not ack[:1].isdigit() or ack[1:] != b"\r":
            raise RecorderError(f"{command}: no valid acknowledge at {self.port.baudrate} baud (got {ack!r})")
        if ack != b"0\r":
            self.dirty = self.screen_pending = False
        return int(ack[:1])

    def _read_line(self, command: str) -> str:
        self.port.timeout = 5.0
        line = self.port.read_until(b"\r", size=512)
        if not line.endswith(b"\r"):
            raise RecorderError(f"{command}: incomplete reply {line!r}")
        self.dirty = False
        time.sleep(0.2)                 # the meter needs a moment before the next command
        return line[:-1].decode("ascii")

    def error_word(self) -> int:
        time.sleep(0.3)
        ack = self.send("ST")
        if ack:
            raise RecorderError(f"ST was rejected with acknowledge {ack}")
        return int(self._read_line("ST"))

    def line(self, command: str) -> str:
        ack = self.send(command)
        if ack:
            raise RecorderError(f"{command}: rejected, acknowledge {ack}, error word {self.error_word()}")
        return self._read_line(command)

    def reading(self, field: int) -> tuple[str | None, int, int | None]:
        """QM <field>: (value text or None, acknowledge, error word after a rejection)."""
        command = f"QM {field}"
        ack = self.send(command)
        # Transmission trouble (3, 4) and the meter's occasional spurious ack 1 (error word 0 or 2,
        # seen on QM 13/23 in TrendPlot) clear on a retry; ack 2 is the meter's real answer.
        for wait_s in (0.3, 0.6, 1.2):
            if ack not in (1, 3, 4):
                break
            time.sleep(wait_s)
            self.port.reset_input_buffer()
            ack = self.send(command)
        if ack == 0:
            return self._read_line(command), 0, None
        word = self.error_word()
        if ack in (3, 4):
            raise RecorderError(f"{command}: acknowledge {ack}, error word {word}")
        return None, ack, word

    def payload(self, command: str, quiet_s: float = QUIET_S) -> bytes:
        """A binary reply: everything after the acknowledge until the line stays quiet."""
        ack = self.send(command)
        # The meter sometimes refuses a QW (ack 1, error word 2) right after the input level
        # changed, while it re-acquires: retry a few times, a little longer apart each time.
        for wait_s in (0.3, 0.6, 1.2):
            if ack not in (1, 3, 4):
                break
            time.sleep(wait_s)
            self.port.reset_input_buffer()
            ack = self.send(command)
        if ack:
            raise RecorderError(f"{command}: rejected, acknowledge {ack}, error word {self.error_word()}")
        buf = bytearray()
        start = last = time.monotonic()
        while True:
            waiting = self.port.in_waiting
            now = time.monotonic()
            if waiting:
                buf += self.port.read(waiting)
                last = time.monotonic()
                self.screen_pending = False
            elif buf and now - last >= quiet_s:
                break
            elif not buf and now - start > FIRST_BYTE_S:
                raise RecorderError(f"{command}: acknowledged, but no data in {FIRST_BYTE_S:g} s")
            else:
                time.sleep(0.02)
            if now - start > PAYLOAD_DEADLINE_S:
                raise RecorderError(f"{command}: still receiving after {PAYLOAD_DEADLINE_S:g} s")
        self.dirty = self.screen_pending = False
        time.sleep(0.2)
        return bytes(buf)

    def set_baud(self, baud: int) -> None:
        ack = self.send(f"PC {baud}")
        if ack:
            raise RecorderError(f"PC {baud} rejected with acknowledge {ack}")
        self.dirty = False
        self.port.baudrate = baud
        time.sleep(0.2)
        self.port.reset_input_buffer()

    def identify(self) -> str:
        identity = self.line("ID")
        if identity.split(";", 1)[0].strip().upper() != "FLUKE 123":
            raise RecorderError(f"not a Fluke 123: {identity!r}")
        self.identity = identity
        return identity

    def _find(self) -> None:
        """Identify the meter at 1200 baud, or at 19200 if a dead session left it there."""
        errors = []
        for baud in (DEFAULT_BAUD, TRANSFER_BAUD, DEFAULT_BAUD):
            self.port.baudrate = baud
            self.port.reset_input_buffer()
            try:
                if errors:
                    self.abort()
                self.identify()
                return
            except RecorderError as e:
                errors.append(str(e))
        raise RecorderError("the meter does not answer: " + "; ".join(errors))

    def restore_baud(self) -> None:
        """Leave the meter idle at 1200 baud, whatever state the session ended in."""
        if self.dirty:
            with contextlib.suppress(OSError):  # a failing port must not skip the recovery below
                self.abort()
        first = self.port.baudrate
        for baud in dict.fromkeys((first, TRANSFER_BAUD, DEFAULT_BAUD)):
            try:
                self.port.baudrate = baud
                self.port.reset_input_buffer()
                self.set_baud(DEFAULT_BAUD)
                self.identify()
                say("meter confirmed at 1200 baud")
                return
            except (RecorderError, OSError):
                with contextlib.suppress(OSError):
                    self.abort()
        raise RecorderError("COULD NOT CONFIRM THE METER AT 1200 BAUD; run --mode probe to recover it")


@contextlib.contextmanager
def meter_session(port: str):
    meter = Meter(port)
    try:
        meter._find()
        say(f"meter: {meter.identity}")
        failure: BaseException | None = None
        try:
            meter.set_baud(TRANSFER_BAUD)
            yield meter
        except BaseException as e:
            failure = e
            raise
        finally:
            with no_ctrl_c():
                try:
                    meter.restore_baud()
                except RecorderError as e:
                    if failure is None:
                        raise
                    # an error is already on its way out (the generator's restore instructions may be in
                    # it): say this one here, and let that one go on
                    say(f"error: {e}")
    finally:
        meter.port.close()


def probe_mode(meter: Meter) -> dict:
    """TrendPlot is on exactly when the meter accepts QM 13."""
    value, ack, word = meter.reading(13)
    return {"meter_mode": "trendplot" if ack == 0 else "scope", "qm13": value,
            "qm13_ack": ack, "qm13_error_word": word}


def require_mode(meter: Meter, mode: str) -> dict:
    found = probe_mode(meter)
    say(f"meter mode: {found['meter_mode']} (QM 13 acknowledge {found['qm13_ack']}, "
        f"error word {found['qm13_error_word']})")
    want = "trendplot" if mode in TREND_MODES else "scope"
    if found["meter_mode"] != want:
        raise RecorderError(f"--mode {mode} needs the meter in {want} mode; it is in {found['meter_mode']} mode. "
                            "Nothing was recorded. (The owner changes the meter's mode by hand.)")
    return found


# ---- the Hantek generator, through freescope-cli --------------------------------------------------

GEN_FLOATS = ("freq", "amplitude", "offset", "duty")


class Generator:
    def __init__(self):
        exe = shutil.which("freescope-cli")
        self.cli = [exe] if exe else [sys.executable, "-m", "freescope.cli"]

    def run(self, *args: str) -> dict:
        command = [*self.cli, "--json", "--wait-scope", "60", *args]
        # Its own process group: a Ctrl-C meant for this script must not kill the restore.
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        done = subprocess.run(command, capture_output=True, text=True, timeout=120, creationflags=flags)
        if done.returncode:
            raise RecorderError(f"freescope-cli {' '.join(args)} failed ({done.returncode}): {done.stderr.strip()}")
        if done.stderr.strip():
            say(f"  freescope-cli: {done.stderr.strip()}")
        return json.loads(done.stdout.strip().splitlines()[-1])

    def state(self) -> dict:
        return self.run("get", "gen")

    @staticmethod
    def set_args(shape: str, freq: float, amplitude: float, offset: float, duty: float, enabled: bool) -> list[str]:
        return ["gen", shape, f"{freq:.12g}", f"{amplitude:.12g}", "--offset", f"{offset:.12g}",
                "--duty", f"{duty:.12g}", "--on" if enabled else "--off"]

    def restore_args(self, saved: dict) -> list[str]:
        return self.set_args(saved["shape"], saved["freq"], saved["amplitude"], saved["offset"],
                             saved["duty"], saved["enabled"])

    def dc(self, level: float, saved: dict) -> float:
        """Output a DC level; returns the level the generator kept."""
        out = self.run(*self.set_args("dc", saved["freq"], saved["amplitude"], round(level, 4), saved["duty"], True))
        return out["offset"]

    def differences(self, saved: dict, now: dict) -> list[str]:
        bad = []
        for key, want in saved.items():
            got = now.get(key)
            if key in GEN_FLOATS:
                if abs(got - want) > 1e-6 * max(1.0, abs(want)):
                    bad.append(f"{key}: was {want}, is {got}")
            elif got != want:
                bad.append(f"{key}: was {want}, is {got}")
        return bad

    @contextlib.contextmanager
    def preserved(self):
        saved = self.state()
        say(f"generator saved: {json.dumps(saved)}")
        if saved["modulation"]["on"] or saved["burst"]["on"]:
            raise RecorderError("the generator has modulation or burst on; this script would not restore that "
                                "faithfully, so it changes nothing. Switch it off first.")
        say("  (to restore by hand: freescope-cli " + " ".join(self.restore_args(saved)) + ")")
        try:
            yield saved
        finally:
            with no_ctrl_c():
                self.restore(saved)

    def restore(self, saved: dict) -> None:
        manual = "freescope-cli " + " ".join(self.restore_args(saved))
        try:
            try:
                self.run(*self.restore_args(saved))
            except (RecorderError, subprocess.TimeoutExpired, ValueError) as e:
                say(f"  generator restore failed ({e}); trying once more")
                self.run(*self.restore_args(saved))
            bad = self.differences(saved, self.state())
        except Exception as e:
            raise RecorderError(f"THE GENERATOR WAS NOT RESTORED ({e}). Run: {manual}") from e
        if bad:
            raise RecorderError(f"THE GENERATOR WAS NOT FULLY RESTORED: {'; '.join(bad)}. Run: {manual}")
        say("generator restored and verified")


# ---- output ----------------------------------------------------------------------------------------

def now_text() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Output:
    """The data directory and its manifest, merged across runs and saved after every file."""

    def __init__(self, directory: Path, meter: Meter, run: str, meter_mode: str, port: str):
        self.dir, self.run, self.meter_mode = directory, run, meter_mode
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "manifest.json"
        self.manifest = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        fields = meter.identity.split(";")
        firmware = fields[1].strip() if len(fields) > 1 else ""
        if self.manifest.get("firmware", firmware) != firmware:
            raise RecorderError(f"{self.path} was recorded on firmware {self.manifest['firmware']}, "
                                f"this meter has {firmware}")
        self.manifest.update({
            "model": "Fluke 123", "firmware": firmware, "identity": meter.identity, "date": now_text(),
            "wiring": {"port": port, "A": "Hantek DSO2D15 generator output",
                       "B": "Hantek DSO2D15 5 V / 1 kHz reference (probe compensation)"},
        })
        self.manifest.setdefault("files", {})
        self.manifest.setdefault("waveforms", {})

    def save(self) -> None:
        temp = self.path.with_suffix(".json.tmp")
        temp.write_text(json.dumps(self.manifest, indent=1) + "\n", encoding="utf-8", newline="\n")
        os.replace(temp, self.path)

    def add_run(self, info: dict) -> None:
        self.manifest.setdefault("runs", []).append(
            {"run": self.run, "date": now_text(), "meter_mode": self.meter_mode, **info})
        self.save()

    def note(self, name: str, command: str, size: int) -> None:
        self.manifest["files"][name] = {"command": command, "meter_mode": self.meter_mode, "run": self.run,
                                        "date": now_text(), "bytes": size}
        say(f"  wrote {name} ({size} bytes)")

    def binary(self, name: str, command: str, data: bytes) -> None:
        (self.dir / name).write_bytes(data)
        self.note(name, command, len(data))
        self.save()

    def text(self, name: str, command: str, text: str) -> None:
        data = text.encode("ascii")
        (self.dir / name).write_bytes(data)
        self.note(name, command, len(data))
        self.save()


def record_waveform(meter: Meter, out: Output, name: str, number: int) -> tuple[dict, list[int]]:
    command = f"QW {number}"
    data = meter.payload(command)
    summary, values = analyse_waveform(data)
    out.manifest["waveforms"][name] = summary
    out.binary(name, command, data)
    say(f"    trace_result={summary['trace_result']} format=0x{summary['format_byte']:02x} "
        f"markers={summary['markers']} count={summary['count_field']} ({summary['count_means']}) "
        f"values {summary['count_min']}..{summary['count_max']} invalid={summary['n_invalid']} "
        f"zero={summary['n_zero']} y_res={summary['y_resolution']:g} x_res={summary['x_resolution']:g}")
    return summary, values


def record_setup(meter: Meter, out: Output, name: str) -> None:
    data = meter.payload("QS")
    info = check_setup(data)
    out.binary(name, "QS", data)
    say(f"    {info['nodes']} setup nodes, all checksums good")


def record_readings(meter: Meter, out: Output, name: str) -> dict:
    values, rejected = {}, {}
    for field in QM_FIELDS:
        value, ack, word = meter.reading(field)
        values[str(field)] = value
        if ack:
            rejected[str(field)] = {"ack": ack, "error_word": word}
    # `null` in the file means acknowledge 2; any other rejection is a surprise that must not be hidden.
    odd = {k: v for k, v in rejected.items() if v["ack"] != 2}
    out.manifest.setdefault("reading_rejections", {})[name] = rejected
    out.text(name, "QM " + "/".join(map(str, QM_FIELDS)), json.dumps(values, indent=1) + "\n")
    say(f"    {json.dumps(values)}")
    if odd:
        say(f"  WARNING: rejected with an acknowledge other than 2: {odd}")
    return values


def record_clock(meter: Meter, out: Output) -> dict:
    clock = {"RD": meter.line("RD"), "RT": meter.line("RT")}
    out.text("rd_rt.json", "RD, RT", json.dumps(clock, indent=1) + "\n")
    return clock


def record_screen(meter: Meter, out: Output) -> None:
    say("  QP 0,0 (screen dump, takes a while)")
    data = meter.payload("QP 0,0", quiet_s=SCREEN_QUIET_S)
    info = check_screen(data)
    out.binary("qp0.bin", "QP 0,0", data)
    say(f"    declared length {info['declared_length']}, {info['bytes_after_comma']} bytes after the comma")


def run_scope(meter: Meter, out: Output) -> None:
    out.text("id.txt", "ID", meter.identity)
    record_setup(meter, out, "qs_scope.bin")
    results = {number: record_waveform(meter, out, f"qw{number}_scope.bin", number)[0]
               for number in SCOPE_WAVEFORMS}
    record_readings(meter, out, "qm_scope.json")
    record_screen(meter, out)
    record_clock(meter, out)
    trend = [number for number, summary in results.items() if summary["trace_result"] == 2]
    if trend:
        raise RecorderError(f"QW {trend} returned TrendPlot records in what should be scope mode")
    say("scope expectations: every file present, every waveform and setup reply starts with #0 -> OK")


def run_trend(meter: Meter, out: Output) -> None:
    out.text("id.txt", "ID", meter.identity)
    record_setup(meter, out, "qs_trend.bin")
    results = {}
    for number in TREND_WAVEFORMS:
        results[number], _ = record_waveform(meter, out, f"qw{number}_trend.bin", number)
    readings = record_readings(meter, out, "qm_trend.json")
    # The screen and clock files are needed even if only TrendPlot was recorded; a scope-mode run owns them.
    if not (out.dir / "qp0.bin").exists():
        record_screen(meter, out)
    clock = record_clock(meter, out)
    out.manifest["trend_clock"] = clock
    out.save()
    missing = [f for f in range(13, 19) if readings[str(f)] is None]
    ok = results[10]["trace_result"] == 2 and not missing
    say(f"trend expectations: QW 10 trace_result={results[10]['trace_result']} (want 2), "
        f"QM 13-18 missing: {missing or 'none'} -> {'OK' if ok else 'NOT MET'}")
    if not ok:
        raise RecorderError("the TrendPlot expectations were not met (files kept for inspection)")


def run_trend_long(meter: Meter, out: Output) -> None:
    clock = {"RD": meter.line("RD"), "RT": meter.line("RT")}
    summary, values = record_waveform(meter, out, "qw10_trend_long.bin", 10)
    if summary["trace_result"] != 2:
        raise RecorderError(f"QW 10 is not a TrendPlot record (trace_result {summary['trace_result']})")
    pairs = len(values) // 2
    filled = len(trend_pairs(values, summary["markers"]["invalid"]))
    out.manifest["trend_long"] = {
        "file": "qw10_trend_long.bin", "date": now_text(), "x_resolution_s": summary["x_resolution"],
        "x_zero": summary["x_zero"], "pairs": pairs, "filled_pairs": filled,
        "filled_span_s": filled * summary["x_resolution"], "admin_stamp": summary["stamp"], "meter_clock": clock,
    }
    out.save()
    say(f"long TrendPlot: x resolution {summary['x_resolution']:g} s, {filled}/{pairs} pairs filled "
        f"(about {filled * summary['x_resolution'] / 60:.1f} min); admin stamp {summary['stamp']!r}, "
        f"meter clock {clock}")
    if filled * summary["x_resolution"] < 20 * 60:
        say("  note: the filled span is under 20 minutes")


# ---- sweeps ----------------------------------------------------------------------------------------

def sweep_levels(first: float, last: float, steps: int) -> list[float]:
    return [round(first + (last - first) * i / (steps - 1), 4) for i in range(steps)]


def histogram(values: list[int]) -> dict[str, int]:
    return {str(k): v for k, v in sorted(Counter(values).items())}


def settled_counts(new_pairs: list) -> dict[str, int]:
    """Counts of a TrendPlot step's settled points only: the later half of its new pairs. The first new
    pairs were plotted before the level changed (readings and the generator call take several seconds
    after the previous QW 10), so they belong to the previous step."""
    return histogram([v for pair in new_pairs[len(new_pairs) // 2:] for v in pair])


IN_RANGE_RULE = ("a step is in range when level_v >= bottom_v (bottom edge of the meter's screen) and neither "
                 "QM 11 nor QM 12 reads 9.9E+37 (the meter's own 'no reading': its reading is off scale)")


def reading_off_scale(text: str | None) -> bool:
    try:
        return text is not None and abs(float(text)) >= 9e37
    except ValueError:
        return False


def step_in_range(step: dict, bottom: float) -> bool:
    """The meter decides, not only the screen edge: in TrendPlot the trace follows the reading, which went
    off scale (9.9E+37) at -1.8 V while the screen edge was -2.0 V."""
    if step["level_v"] < bottom:
        return False
    return not any(reading_off_scale(step.get(f"qm{field}")) for field in (11, 12))


def classify(steps: list[dict], key: str, bottom: float) -> dict:
    """What a format's counts looked like in range and below it (the evidence for the marker rule)."""
    inside, below, markers = Counter(), Counter(), []
    for step in steps:
        record = step[key]
        if record["markers"] not in markers:
            markers.append(record["markers"])
        target = inside if step_in_range(step, bottom) else below
        for count, n in record["counts"].items():
            # "invalid" points are left out, except when the header names 0: zeros are the evidence.
            if int(count) == 0 or int(count) != record["markers"]["invalid"]:
                target[int(count)] += n
    return {
        "markers_seen_in_headers": markers,
        "lowest_count_in_range": min(inside, default=None),
        "zero_seen_in_range": 0 in inside,
        "counts_below_range": {str(k): v for k, v in sorted(below.items())},
        "zero_seen_below_range": 0 in below,
    }


def check_fixed_range(first: dict, now: dict) -> None:
    if not now["dc_coupled"]:
        raise RecorderError("the meter's channel A is AC coupled; the sweep needs DC coupling")
    for key in ("y_zero", "y_resolution"):
        if now[key] != first[key]:
            raise RecorderError(f"the meter's range changed during the sweep ({key} {first[key]} -> {now[key]}); "
                                "set a fixed (manual) range and rerun with --overwrite")


def sweep_files(out_dir: Path, mode: str) -> list[Path]:
    return [p for pattern in SWEEP_PATTERNS[mode] for p in out_dir.glob(pattern)]


def drop_old_sweep(out: Output, mode: str) -> None:
    """Remove an earlier sweep (only reached with --overwrite), so no stale step files remain."""
    for path in sweep_files(out.dir, mode):
        path.unlink()
        out.manifest["files"].pop(path.name, None)
        out.manifest["waveforms"].pop(path.name, None)
    out.save()                          # the files are gone: the manifest must say so before recording starts


def sweep_readings(meter: Meter, step: dict) -> None:
    """The live readings at this level: QM 11 (main) and QM 12 (sub, which may be the DC value)."""
    for field in (11, 12):
        value, ack, word = meter.reading(field)
        step[f"qm{field}"] = value
        if ack:
            step[f"qm{field}_rejected"] = {"ack": ack, "error_word": word}
    say(f"  QM 11 = {step['qm11']}, QM 12 = {step['qm12']}")


def run_sweep(meter: Meter, out: Output, args, gen: Generator, saved: dict) -> None:
    steps: list[dict] = []
    section = {"date": now_text(), "bottom_v": args.bottom, "settle_s": args.settle, "generator_saved": saved,
               "in_range_rule": IN_RANGE_RULE,
               "complete": False, "steps": steps}
    out.manifest["sweep"] = section
    first: dict[int, dict] = {}          # per format: QW 10 and QW 11 scale the same range differently
    for n, level in enumerate(sweep_levels(args.from_v, args.to_v, args.steps), 1):
        kept = gen.dc(level, saved)
        say(f"step {n}/{args.steps}: DC {kept:g} V ({'in range' if kept >= args.bottom else 'below range'})")
        time.sleep(args.settle)
        step = {"n": n, "level_v": kept, "requested_v": level, "files": {}}
        sweep_readings(meter, step)
        for number in (11, 10):
            name = f"qw{number}_sweep_{n:02d}.bin"
            summary, values = record_waveform(meter, out, name, number)
            if summary["trace_result"] == 2:
                raise RecorderError("this is a TrendPlot record; the sweep needs scope mode")
            check_fixed_range(first.setdefault(number, summary), summary)
            step["files"][f"qw{number}"] = name
            step[f"qw{number}"] = {"markers": summary["markers"], "count_min": summary["count_min"],
                                   "count_max": summary["count_max"], "counts": histogram(values),
                                   "y_zero": summary["y_zero"], "y_resolution": summary["y_resolution"]}
        steps.append(step)
        section["formats"] = {key: classify(steps, key, args.bottom) for key in ("qw11", "qw10")}
        out.save()
    section["complete"] = True
    out.save()
    for key, result in section["formats"].items():
        say(f"{key}: lowest in range {result['lowest_count_in_range']}, zero in range "
            f"{result['zero_seen_in_range']}, zero below range {result['zero_seen_below_range']}")


def new_trend_pairs(before: list, before_res: float, now: list, now_res: float) -> list:
    """The pairs added since the previous record, also when the meter has compressed the time axis."""
    kept = len(before) if now_res == before_res else -int(-len(before) * before_res // now_res)
    return now[kept:] if len(now) > kept else []


def run_trend_sweep(meter: Meter, out: Output, args, gen: Generator, saved: dict) -> None:
    steps: list[dict] = []
    section = {"date": now_text(), "bottom_v": args.bottom, "dwell_s": args.dwell, "generator_saved": saved,
               "method": "one TrendPlot run, a held-step DC staircase; each record is cumulative, new_pairs are "
                         "the pairs filled during that step; only the later half of them (settled at the new "
                         "level) is counted, because the first ones were plotted before the level changed",
               "in_range_rule": IN_RANGE_RULE,
               "complete": False, "steps": steps}
    out.manifest["trend_sweep"] = section
    data = meter.payload("QW 10")
    start, values = analyse_waveform(data)
    if start["trace_result"] != 2:
        raise RecorderError(f"QW 10 is not a TrendPlot record (trace_result {start['trace_result']})")
    if not start["dc_coupled"]:
        say(f"  WARNING: the TrendPlot's coupling byte 0x{start['coupling_byte']:02x} has no DC bit")
    if start["markers"]["invalid"] == 0:
        raise RecorderError("this TrendPlot names 0 as its invalid marker, so unfilled points cannot be told "
                            "from zeros; the new points of each step cannot be found")
    before = trend_pairs(values, start["markers"]["invalid"])
    res = start["x_resolution"]
    section["before"] = {"x_resolution_s": res, "filled_pairs": len(before), "dc_coupled": start["dc_coupled"],
                         "y_zero": start["y_zero"], "y_resolution": start["y_resolution"]}
    say(f"TrendPlot now: x resolution {res:g} s, {len(before)} filled pairs")
    for n, level in enumerate(sweep_levels(args.from_v, args.to_v, args.steps), 1):
        dwell = args.dwell if args.dwell is not None else max(15.0, 8 * res)
        kept = gen.dc(level, saved)
        say(f"step {n}/{args.steps}: DC {kept:g} V ({'in range' if kept >= args.bottom else 'below range'}), "
            f"holding {dwell:g} s")
        time.sleep(dwell)
        step = {"n": n, "level_v": kept, "requested_v": level, "dwell_s": dwell}
        sweep_readings(meter, step)
        name = f"qw10_trend_sweep_{n:02d}.bin"
        summary, values = record_waveform(meter, out, name, 10)
        if summary["trace_result"] != 2:
            raise RecorderError("TrendPlot stopped during the sweep")
        # Not seen on the bench yet whether a TrendPlot rescales itself: keep recording and say so, because
        # every step carries its own scaling.
        if any(summary[key] != start[key] for key in ("y_zero", "y_resolution")):
            step["scale_changed"] = True
            say(f"  WARNING: the TrendPlot's vertical scale differs from the start (y_zero {summary['y_zero']:g}, "
                f"y_resolution {summary['y_resolution']:g})")
        step["readings_13_15"] = {str(f): meter.reading(f)[0] for f in (13, 14, 15)}
        now = trend_pairs(values, summary["markers"]["invalid"])
        new = new_trend_pairs(before, res, now, summary["x_resolution"])
        say(f"  {len(new)} new pairs")
        if len(new) < 3:
            say("  WARNING: fewer than 3 new pairs at this level; use a longer --dwell")
        step["files"] = {"qw10_trend": name}
        step["x_resolution_s"], step["filled_pairs"], step["new_pairs"] = summary["x_resolution"], len(now), new
        step["qw10_trend"] = {"markers": summary["markers"],
                              "counts": settled_counts(new),
                              "y_zero": summary["y_zero"], "y_resolution": summary["y_resolution"]}
        before, res = now, summary["x_resolution"]
        steps.append(step)
        section["formats"] = {"qw10_trend": classify(steps, "qw10_trend", args.bottom)}
        out.save()
    section["complete"] = True
    out.save()
    result = section["formats"]["qw10_trend"]
    say(f"qw10_trend: lowest in range {result['lowest_count_in_range']}, zero in range "
        f"{result['zero_seen_in_range']}, zero below range {result['zero_seen_below_range']}")


# ---- main ------------------------------------------------------------------------------------------

def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--port", default="COM6")
    p.add_argument("--mode", required=True,
                   choices=("probe", "gen-check", "scope", "trend", "trend-long", "sweep", "trend-sweep"))
    p.add_argument("--out", type=Path, help="data directory (not needed for probe and gen-check)")
    p.add_argument("--no-gen", action="store_true",
                   help="scope mode: leave the Hantek generator alone (default: 1 kHz 1 Vpp sine, then restore)")
    p.add_argument("--from", dest="from_v", type=float, help="sweep: first DC level (V), inside the range")
    p.add_argument("--to", dest="to_v", type=float, help="sweep: last DC level (V), below the screen")
    p.add_argument("--bottom", type=float, help="sweep: voltage at the bottom edge of the meter's screen")
    p.add_argument("--steps", type=int, default=10, help="sweep: number of levels (default 10)")
    p.add_argument("--settle", type=float, default=3.0, help="sweep: seconds to wait after each level")
    p.add_argument("--dwell", type=float, help="trend-sweep: seconds per level "
                                               "(default: 8 trend points, at least 15 s)")
    p.add_argument("--overwrite", action="store_true", help="sweep: replace the files of an earlier sweep")
    args = p.parse_args(argv)
    if args.mode not in ("probe", "gen-check") and args.out is None:
        p.error(f"--mode {args.mode} needs --out")
    if args.mode in SWEEP_PATTERNS:
        if args.from_v is None or args.to_v is None or args.bottom is None:
            p.error(f"--mode {args.mode} needs --from, --to and --bottom")
        if not 2 <= args.steps <= 99:
            p.error("--steps must be 2..99")
        if max(abs(args.from_v), abs(args.to_v)) > DC_LIMIT_V:
            p.error(f"the Hantek generator's DC level is limited to +/-{DC_LIMIT_V} V")
        if not args.from_v >= args.bottom > args.to_v:
            p.error("the sweep must go down across the edge: --from >= --bottom > --to")
    return args


def gen_check() -> None:
    """Save the generator, set a DC level, read it back, restore, verify. The meter is not touched."""
    gen = Generator()
    with gen.preserved() as saved:
        for level in (-0.5, 0.25):
            kept = gen.dc(level, saved)
            now = gen.state()
            say(f"set DC {level:g} V: kept {kept:g}, reads shape={now['shape']} offset={now['offset']:g} "
                f"enabled={now['enabled']}")
            if now["shape"] != "dc" or abs(now["offset"] - level) > 0.02 or not now["enabled"]:
                raise RecorderError("the generator did not take the DC level")


def record(args) -> None:
    if args.mode in SWEEP_PATTERNS and sweep_files(args.out, args.mode) and not args.overwrite:
        raise RecorderError(f"{args.mode} files already exist in {args.out}; rerun with --overwrite")
    gen = Generator()
    with meter_session(args.port) as meter:
        found = require_mode(meter, args.mode)
        status = meter.line("IS")
        error = meter.error_word()
        say(f"IS {status}, ST {error}")
        out = Output(args.out, meter, args.mode, found["meter_mode"], args.port)
        info = {"IS": status, "ST": error, "qm13_ack": found["qm13_ack"],
                "qm13_error_word": found["qm13_error_word"]}
        if args.mode == "scope":
            if args.no_gen:
                run_scope(meter, out)
            else:
                with gen.preserved():
                    info["generator"] = gen.run("gen", "sine", "1000", "1", "--offset", "0", "--on")
                    say(f"generator for this run: {json.dumps(info['generator'])}")
                    time.sleep(3.0)
                    run_scope(meter, out)
        elif args.mode in ("trend", "trend-long"):
            try:                        # reading the generator is harmless; it documents what channel A saw
                info["generator"] = gen.state()
            except (RecorderError, OSError, ValueError, subprocess.TimeoutExpired) as e:
                say(f"note: generator state not recorded: {e}")
            (run_trend if args.mode == "trend" else run_trend_long)(meter, out)
        else:
            with gen.preserved() as saved:
                drop_old_sweep(out, args.mode)
                (run_sweep if args.mode == "sweep" else run_trend_sweep)(meter, out, args, gen, saved)
        info["IS_after"] = meter.line("IS")
        out.add_run(info)


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        if args.mode == "gen-check":
            gen_check()
        elif args.mode == "probe":
            with meter_session(args.port) as meter:
                found = probe_mode(meter)
                say(json.dumps({**found, "IS": meter.line("IS"), "ST": meter.error_word()}))
        else:
            record(args)
    except KeyboardInterrupt:
        say("interrupted")
        return 130
    except (RecorderError, OSError, ValueError, subprocess.TimeoutExpired) as e:
        say(f"error: {e}")
        return 2
    say("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
