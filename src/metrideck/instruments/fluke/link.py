"""Transaction-level serial link to a Fluke ScopeMeter: one `exchange()` is one command, its acknowledge
and its whole reply. Whatever interrupts a transaction, the meter is stopped with ESC, and the session
ends with the meter back at 1200 baud.
"""
from __future__ import annotations

import contextlib
import enum
import logging
import time
from collections.abc import Callable
from typing import Any, Literal, NoReturn, Protocol

from ...errors import DsoError, FlukeRejected, ProtocolError, ScopeTimeout
from .codec import ACK_TEXT, explain_error, parse_setup, split_waveform, waveform_framing
from .profiles import PROFILE_123, FlukeProfile

log = logging.getLogger(__name__)

DEFAULT_BAUD = 1200            # the meter's speed at power-on, and how every session leaves it
TRANSFER_BAUD = 19200
_ESC = b"\x1b"
# The meter honours XOFF from the host: one stray 0x13 (noise while the baud rate changes, or bytes sent at
# the wrong speed) silences it until XON. Every command and ESC goes after an XON, which it otherwise ignores.
_XON = b"\x11"
_XON_XOFF = b"\x11\x13"

_REPLY_DEADLINE_S = 10.0
_SCREEN_DEADLINE_S = 60.0      # a screen transfer takes about 20 s
_PROBE_S = 3.0                 # for ID and PC
_READ_BASE_S = 3.0             # per read, plus the time its bytes take on the wire
_SCREEN_FIRST_BYTE_S = 15.0    # the meter takes a while to start a screen dump
_PAUSE_S = 0.2                 # after a line reply or a baud switch the meter needs a moment
_QUIET_S = 1.5                 # no byte for this long: an abandoned transfer has ended (QP pauses ~1 s)
_ABORT_LIMIT_S = _SCREEN_DEADLINE_S         # an abort drains for at most this long: a whole screen
_SPEEDS_SEARCHED = 3           # open, resync and the recovery of 1200 baud each look for the meter at up to 3
_IDS_PER_SPEED = 2             # ... and a recovery asks a silent one twice at each
_STATUS_PAUSE_S = 0.3         # before asking ST why a command was rejected
_SETTLE_S = 2.0                # after a setup block, DS and RI: the meter must not hear anything meanwhile
_FAST_PS_SETTLE_S = 0.6         # post-PS settle on USB VCP meters (`profile.fast_ps`), bench-verified on 190-202
_SETTLING_COMMANDS = ("DS", "RI")
_RETRIED_ACKS = (1, 3, 4)      # a 123 that is busy re-acquiring refuses a good query, sometimes twice
_RETRY_PAUSES_S = (0.3, 0.6, 1.2)
_CONFIRM_S = 2.0               # for an acknowledge that is asked for again if it does not come
_HELD_INTERRUPTS = 5           # Ctrl-C presses close() absorbs while it restores 1200 baud
# A command goes out one byte at a time with a gap between the bytes. Bench, 2026-11-30: at 19200 baud
# the meter misheard 7 to 10 % of commands sent whole (acknowledge 1, or no answer until ESC); sent one
# byte at a time about 15 ms apart there were none in 600, and at 1200 baud none in 401. The sleep is asked
# for 10 ms because on Windows with Python 3.10 a sleep that short lasts about 15 ms, which is the gap that
# was measured. ESC is not paced. A PS block goes out in 4-byte chunks with the same gap. Bench, 2026-12-09,
# 199C at 19200 baud: 38/40 whole with 2 slow refusals and a stray XON, 40/40 at 1200 baud, 60/60 at
# 2.7 s per block in 16-byte chunks 10 ms apart with the meter idle. Bench, 2026-12-10, with the meter
# busy acquiring: 16-byte chunks were corrupted in transit (checksum error 16384, or no acknowledge and a
# stray XON), while 4-byte chunks took 17/17 (about 10 s per set) and 1-byte chunks 17/17 (about 18 s).
# There is no flush()
# after a byte: pySerial's polls out_waiting on Windows with no timeout, so a stalled transmit queue would hang
# the command. Each write is bounded by write_timeout, and the gap is about 30 times a byte's time on the wire.
_CHAR_GAP_S = 0.01
_PS_CHUNK = 4

# The most body bytes a documented Fluke sample block can hold, so a corrupt length is refused instead of
# asked for: pyserial's `read(n)` allocates a buffer of `n` before a byte of the reply arrives, and a 190
# sample block announces its length in four bytes (appendix F), which is how a damaged reply would ask this
# program for two gigabytes. The reference's own formats bound it (p. 68, and appendix G's interpreter):
# one format byte, three markers of the width of one value (bits 0-2: at most 7 bytes), a 2-byte count of
# steps, and at most 65535 steps of at most three values of at most seven bytes each.
MAX_SAMPLE_BLOCK_BYTES = 1 + 3 * 7 + 2 + 65535 * 3 * 7

_NOT_IN_THIS_STATE = "execution error: the command is not valid in the meter's present state"
_TRENDPLOT_HINT = " (for example TrendPlot is off)"     # for readings and waveforms only


class Reply(enum.Enum):
    """What follows a command's `0<CR>` acknowledge."""

    ACK = "ack"          # nothing
    LINE = "line"        # one line of text
    BLOCKS = "blocks"    # QW: `#0` blocks, `,` between them, final CR
    SETUP = "setup"      # QS: `#0`, nodes, final CR
    SCREEN = "screen"    # QP: `<digits>,` and Epson graphics up to the footer


def session_allowance_s() -> float:
    """What finding the meter and agreeing on a speed with it may take once: an open with its identification, a
    resync, or the restore of 1200 baud when a link is closed.

    One whole drain of what an earlier transfer or session left running (_ABORT_LIMIT_S, 60 s); at each of 3
    speeds 2 unanswered `ID`s, each its probe deadline and the quiet that ends the abort after it
    (3 x 2 x (3 + 1.5) = 27 s); one `PC` (3 + 0.2 s); and the proof of the new speed, 4 tries that each wait
    for the acknowledge and the reply and then abort (4 x (2 + 3 + 1.5) = 26 s, and 2.1 s of pauses between
    them): 118.3 s.

    It is not the time on a line that never falls quiet, where every one of those aborts would drain for its
    whole 60 s: a session is allowed one such drain."""
    unanswered_id = _PROBE_S + _QUIET_S
    proof = (1 + len(_RETRY_PAUSES_S)) * (_CONFIRM_S + _PROBE_S + _QUIET_S) + sum(_RETRY_PAUSES_S)
    return _ABORT_LIMIT_S + _SPEEDS_SEARCHED * _IDS_PER_SPEED * unanswered_id + _PROBE_S + _PAUSE_S + proof


def worst_case_s(reply: Reply, timeout_s: float | None = None, *, attempts: int | None = None,
                 sessions: int = 1) -> float:
    """How long one operation on a meter may take while the link is still recovering by its own bounded paths:
    what a caller's watchdog must outlast.

        attempts x (the reply deadline + the longest drain of the abort that may end that try)
        + the pauses between the tries
        + after a refusal, the `ST` that asks why: its pause, its deadline and its abort
        + the settle time after an action
        + sessions x `session_allowance_s()`: the open before the operation, and each resync or restore of
          1200 baud (the close of a link that lost the meter's speed included)

    The reply deadline is `timeout_s`, else the link's own for `reply`: 60 s for a screen, 10 s otherwise.
    `attempts`: how many tries, each with its deadline and drain (None: as `exchange` makes them, the first and
    a resend after each of 3 refusals or silences).

    For an exchange: 4 x (10 + 60) + 2.1 + (0.3 + 10 + 60) + 2 + 118.3 = 472.7 s; a screen, 672.7 s."""
    if timeout_s is None:
        timeout_s = _SCREEN_DEADLINE_S if reply is Reply.SCREEN else _REPLY_DEADLINE_S
    if attempts is None:
        attempts = 1 + len(_RETRY_PAUSES_S)
    refusal = _STATUS_PAUSE_S + _REPLY_DEADLINE_S + _ABORT_LIMIT_S
    return (attempts * (timeout_s + _ABORT_LIMIT_S) + sum(_RETRY_PAUSES_S) + refusal + _SETTLE_S
            + sessions * session_allowance_s())


class _Refused(ProtocolError):
    """`identify_only`: something answered `ID` with a refusal."""


def _block_parts(command: str) -> tuple[str, ...]:
    """Which blocks the answer to this command holds, in the order it holds them. Only `QW` answers blocks,
    and its modifier says how much of the trace is coming: `QW <n>` is administration then samples, `QW <n>,S`
    the administration block alone and `QW <n>,V` the samples alone (190 reference p. 41)."""
    name, _, argument = command.partition(" ")
    modifier = argument.partition(",")[2].strip().upper() if name.upper() == "QW" else ""
    if modifier == "S":
        return ("administration",)
    if modifier == "V":
        return ("sample",)
    return ("administration", "sample")


class FlukeLink(Protocol):
    """Everything the meter model needs from a connection to a meter."""

    identity: str

    def exchange(self, command: str | bytes, reply: Reply, *, timeout_s: float | None = None,
                 retry_rejected: bool = False, single_resend: bool = False) -> bytes: ...

    def program_setup(self, raw: bytes) -> None: ...

    def power_off(self) -> None: ...

    def resync(self) -> None: ...

    def settle_command(self, command: Literal["RI", "DS"]) -> None: ...

    def close(self) -> None: ...


def _open_serial(port: str, baud: int, **kwargs: Any) -> Any:
    try:
        from serial import Serial
    except ImportError as e:
        raise ProtocolError("Fluke capture requires pyserial. Install metrideck[fluke] and check "
                            "that the unrelated 'serial' package is not shadowing pyserial.") from e
    # No xonxoff: waveform, setup and screen replies are binary and contain 0x11 and 0x13. It is turned on
    # only while a PS block is sent (SerialLink.program_setup).
    return Serial(port, baud, **kwargs)


def _explain(command: str, ack: int, word: int | None) -> str:
    if word:
        return explain_error(word)
    kind = ACK_TEXT.get(ack, f"acknowledge {ack}")
    if word is None:
        return kind
    if ack != 2:
        return f"{kind}: the meter gave no further reason (error word 0)"
    # A real 123 answers a query that needs TrendPlot (and QS of an empty register) with acknowledge 2
    # and an empty error word.
    return _NOT_IN_THIS_STATE + (_TRENDPLOT_HINT if command.startswith(("QM", "QW")) else "")


class SerialLink:
    """A `FlukeLink` over the optical serial cable, for a meter of `profile`'s model. Not thread safe."""

    def __init__(self, port: str, *, profile: FlukeProfile = PROFILE_123, transfer_baud: int | None = None,
                 open_port: Callable[..., Any] | None = None):
        self.port = port
        self.profile = profile
        self.identity = ""
        self.firmware = ""
        self.unrestored: str | None = None          # why `close()` could not confirm the meter at 1200 baud
        self._transfer_baud = profile.transfer_baud if transfer_baud is None else transfer_baud
        self._open_port = open_port or _open_serial
        self._port: Any = None
        self._confirmed_baud: int | None = None     # the last speed a reply proved
        self._requested_baud: int | None = None     # the speed the last PC asked for
        self._uncertain = False                     # a PC is on its way: the meter may be at either speed
        self._recovery_failed = False               # the meter did not answer at any speed _recover tried
        # How far the reply of the transaction in progress has got, for _abort: of what kind, whether its
        # acknowledge has been read, and whether any byte after the acknowledge has arrived.
        self._reply_kind: Reply | None = None
        self._reply_acked = False
        self._reply_started = False
        self._reply_parts: tuple[str, ...] = ()     # the blocks a BLOCKS reply was asked for, in order
        self._settle_end: float | None = None       # when the meter may be spoken to again after an action

    def hold(self, wait_s: float | None = None) -> contextlib.AbstractContextManager[None]:
        """Nothing to take: a direct link has no broker, and the port is this program's alone."""
        return contextlib.nullcontext()

    @property
    def _who(self) -> str:
        """This meter, as its errors and this link's logs name it: "Fluke 123 on COM6"."""
        return f"{self.profile.display_name} on {self.port}"

    # ---- session ----------------------------------------------------------------------------------

    @property
    def _fixed_baud(self) -> bool:
        """True for a meter that has one speed and no `PC` to move it: the 2012 reference says `PC` is "not
        used with 190-series-II" (p. 25), and such a Series II has a USB port instead. Its link opens at the
        profile's speed, never asks the meter for another one, and never looks for it at another one."""
        return self.profile.baud == "fixed"

    @property
    def _power_on_baud(self) -> int:
        """The speed to open the port at and to leave the meter at: 1200 for a meter that is moved to a
        transfer speed with `PC`, and the profile's own speed for one that has only that speed."""
        return self._transfer_baud if self._fixed_baud else DEFAULT_BAUD

    def _speeds_to_try(self, searched: tuple[int, ...]) -> tuple[int, ...]:
        """The speeds to look for this meter at, in order. A meter with one speed is looked for at that speed
        only: it has no `PC`, so trying another one would only be bytes on a wire the meter is not listening
        to, and a meter found at a speed the host never asked for is a fault to report, not to work around."""
        if self._fixed_baud:
            return (self._power_on_baud,)
        return tuple(dict.fromkeys(searched))

    def open(self, *, identify: bool = True) -> None:
        """Open the port at 1200 baud and, unless `identify` is False, find the meter and go to the transfer
        speed. Without it nothing is sent: for a meter that is off, which only `power_on()` can speak to.
        A meter with one speed is opened at that speed."""
        self._port = self._open_port(self.port, self._power_on_baud, timeout=_READ_BASE_S, write_timeout=1)
        self._confirmed_baud = self._requested_baud = None
        self._uncertain = self._recovery_failed = False
        self.unrestored = None
        try:
            time.sleep(_PAUSE_S)
            if identify:
                self.identify()
        except BaseException:
            self.close()
            raise

    def identify_only(self, timeout_s: float) -> str | None:
        """For a scan: the ID of whatever is on the port, or None if nothing answers. Open at 1200 baud, ESC,
        drain, `ID`; if that goes unanswered, the same at 19200 baud - or at the one speed of a meter that has
        only one. The port is closed again whatever happens.

        Nothing that could change a meter is sent: no `PC`, so the meter stays at the speed it was at, and no
        `ST` after a refusal, which would clear its error word. `timeout_s` bounds, at each speed, both the
        wait for the line to fall quiet before `ID` and the wait for the reply. A device that goes on refusing
        `ID` is an error."""
        self._port = self._open_port(self.port, self._power_on_baud, timeout=timeout_s, write_timeout=1)
        try:
            time.sleep(_PAUSE_S)
            for baud in self._speeds_to_try((DEFAULT_BAUD, TRANSFER_BAUD)):
                try:
                    return self._ask_id(baud, timeout_s)
                except _Refused:
                    raise                       # it answered, so this is its speed
                except (ProtocolError, ScopeTimeout) as e:
                    log.debug("%s: no ID at %d baud: %s", self.port, baud, e)
            return None
        finally:
            try:
                self._port.close()
            except OSError as e:
                log.warning("closing %s failed: %s", self.port, e)

    def _ask_id(self, baud: int, timeout_s: float) -> str:
        """`ID` at `baud` for `identify_only`, asked again if refused as a busy meter refuses a good query."""
        self._port.baudrate = baud
        ack = 0
        for pause in (0.0, *_RETRY_PAUSES_S):
            time.sleep(pause)
            self._abort(_PAUSE_S, limit_s=timeout_s)        # ESC and XON, then drop what is left over
            deadline = time.monotonic() + timeout_s
            ack = self._send(b"ID\r", deadline)
            if ack == 0:
                return self._read_line(deadline).decode("ascii", "replace")
            if ack not in _RETRIED_ACKS:
                break
        raise _Refused(f"the device on {self.port} refused ID (acknowledge {ack})")

    def identify(self) -> None:
        """Find the meter (at 1200 baud, or left at the transfer speed), read its identity, go to the
        transfer speed."""
        identity = self._find()
        fields = [field.strip() for field in identity.split(";")]
        if not self.profile.id_match(identity):
            raise ProtocolError(f"{self.port} does not identify as a {self.profile.display_name}")
        self.identity = identity
        self.firmware = fields[1] if len(fields) > 1 else ""
        if self._confirmed_baud != self._transfer_baud:
            self._set_baud(self._transfer_baud)

    def power_off(self) -> None:
        """GD: the meter switches itself off. It goes back to 1200 baud first, which is where it will be when it
        is switched on again, and nothing is sent after GD: `close()` has no speed to restore on a meter that
        is off. Per the manual; not verified on a real meter."""
        self._restore_default_baud()
        self._transact("GD", b"GD\r", Reply.ACK)

    def power_on(self) -> None:
        """SO: switch a meter that is off on (it only does on its power adapter). It hears 1200 baud and nothing
        else, so no identification comes first; the settle time follows the acknowledge. Per the manual; not
        verified on a real meter."""
        try:
            self._transact("SO", b"SO\r", Reply.ACK)
        except ScopeTimeout as e:
            raise ScopeTimeout(f"{self._who} did not answer SO. A meter that is off switches on "
                               "only while it is on its power adapter (the cable's port must also be at 1200 "
                               "baud, which is where a meter that is off listens).") from e
        time.sleep(_SETTLE_S)

    @property
    def lost(self) -> bool:
        """A baud recovery failed: the meter's speed is not known, so host and meter may not agree and only a
        new session (close, then open) can be trusted."""
        return self._uncertain

    def close(self) -> None:
        """Leave the meter at the speed the port was opened at - 1200 baud, or the one speed of a meter that
        has only that one - and close the port. A baud that cannot be restored is logged, and `unrestored`
        says why.

        Ctrl-C does not cut this short: the restore starts again from wherever it was interrupted (the
        link's state says how far the meter got), the port is closed, and then the first Ctrl-C is raised.
        Every wait in it is bounded, and so is the number of interrupts it will absorb."""
        if self._port is None or not self._port.is_open:
            return
        held: KeyboardInterrupt | None = None
        try:
            for _ in range(_HELD_INTERRUPTS + 1):
                try:
                    self.unrestored = self._restore_for_close()
                except KeyboardInterrupt as e:
                    held = held or e
                    continue
                break
            else:
                self.unrestored = "interrupted too often"
                log.warning("%s: interrupted too often to restore %d baud", self._who, self._power_on_baud)
        finally:
            for _ in range(_HELD_INTERRUPTS + 1):
                try:
                    self._port.close()
                except KeyboardInterrupt as e:
                    held = held or e
                    continue
                except OSError as e:
                    log.warning("%s: closing %s failed: %s", self.profile.display_name, self.port, e)
                break
        if held is not None:
            raise held

    def _restore_default_baud(self) -> None:
        """Back to the speed the meter was opened at: 1200 for a meter that is moved to a transfer speed with
        `PC`, and the profile's own speed for one that has only that speed and no `PC` to move it."""
        if self._uncertain:
            if not self._recovery_failed:           # one bounded recovery per failure
                self._recover()
        elif self._confirmed_baud not in (None, self._power_on_baud):
            self._set_baud(self._power_on_baud)     # recovers if the PC is cut off or goes unanswered

    def _restore_for_close(self) -> str | None:
        """`close()`'s restore: None once the meter is known to be at the speed it was opened at (or was never
        moved from it), else why that is not known. A meter that still answers gets one more try, after ESC: it
        may only have refused a good `PC 1200`."""
        why, error = self._try_restore()
        if why is not None and not self._recovery_failed:       # (that flag: it does not answer at all)
            self._abort(_PAUSE_S)
            why, error = self._try_restore()
        if why is not None:
            log.warning("%s: could not restore %d baud: %s", self._who, self._power_on_baud, why,
                        exc_info=error)
        return why

    def _try_restore(self) -> tuple[str | None, Exception | None]:
        """One restore, judged by what the meter's replies have proved, not by whether anything was raised."""
        failure: Exception | None = None
        try:
            self._restore_default_baud()
        except Exception as e:  # noqa: BLE001 - the port is closed whatever went wrong
            failure = e
        if not self._uncertain and self._confirmed_baud in (None, self._power_on_baud):
            return None, None
        named = f"no reply proved the meter is at {self._power_on_baud} baud"
        return (named if failure is None else str(failure)), failure

    def resync(self) -> None:
        """Find the speed the meter is at (after a reset or default setup), then go to the transfer baud. A
        meter with one speed is looked for at that speed, and has no transfer speed to go to."""
        if self._uncertain:
            self._recover()
        failure: Exception | None = None
        speeds = self._speeds_to_try((self._port.baudrate, DEFAULT_BAUD, self._transfer_baud, TRANSFER_BAUD))
        for baud in speeds:
            try:
                self._identify(baud)
                break
            except (DsoError, OSError) as e:
                failure = e
        else:
            self._uncertain = True              # the host's speed has been changed and nothing proved it
            raise ScopeTimeout(f"{self._who} does not answer at any baud rate: {failure}") from failure
        if self._confirmed_baud != self._transfer_baud:
            self._set_baud(self._transfer_baud)

    def settle_command(self, command: Literal["RI", "DS"]) -> None:
        """DS or RI and the resync after it, as one call (the meter may be back at its power-on speed). The
        exchange holds the 2 s of quiet after the command, and recovers by itself if it is interrupted."""
        self.exchange(command, Reply.ACK)
        self.resync()

    # ---- transactions -----------------------------------------------------------------------------

    def exchange(self, command: str | bytes, reply: Reply, *, timeout_s: float | None = None,
                 retry_rejected: bool = False, single_resend: bool = False) -> bytes:
        """Send one command and return its reply without the acknowledge. A `str` gets its CR here;
        `bytes` are sent as given. `retry_rejected` resends up to three times after acknowledge 1, 3 or 4.
        `single_resend` is the other policy: after acknowledge 1 or silence, ESC and then one resend, and no more
        (the 199C's authorised stop-recording download, which the generic retry would resend up to three times)."""
        if isinstance(command, str):
            name, wire = command, command.encode("ascii") + b"\r"
        else:
            name, wire = command.rstrip(b"\r").decode("ascii", "replace"), command
        return self._transact(name, wire, reply, timeout_s, retry_rejected, single_resend=single_resend)

    def program_setup(self, raw: bytes) -> None:
        """PS: send a setup block exactly as given (it ends in its own CR) and let the meter settle."""
        self._settle_end = None
        try:
            self._transact("PS", b"PS\r", Reply.ACK)
            deadline = time.monotonic() + _REPLY_DEADLINE_S
            # The meter paces the block it receives with XOFF/XON (seen on the bench), so software flow
            # control is on for the block and its acknowledge only: every reply that could contain
            # 0x11 or 0x13 is read with it off.
            write_timeout = self._port.write_timeout
            settle_s = _FAST_PS_SETTLE_S if self.profile.fast_ps else _SETTLE_S
            try:
                self._port.xonxoff = True
                try:
                    if self.profile.fast_ps:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise self._silent()
                        self._port.write_timeout = remaining
                        self._port.write(raw)
                    else:
                        for offset in range(0, len(raw), _PS_CHUNK):
                            if offset:
                                if deadline - time.monotonic() <= 0:
                                    raise self._silent()
                                time.sleep(_CHAR_GAP_S)
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise self._silent()
                            self._port.write_timeout = remaining
                            self._port.write(raw[offset:offset + _PS_CHUNK])
                finally:
                    # The meter may act on the block as soon as it has it, so from the end of the write,
                    # whatever happens, it hears nothing for the settle time. A write that failed part-way
                    # may have been heard in part: the settle then counts from the failure.
                    self._settle_end = time.monotonic() + settle_s
                ack = self._read_ack(deadline, skip=_XON_XOFF)
            finally:
                self._port.xonxoff, self._port.write_timeout = False, write_timeout
            if ack:
                self._settle_end = None             # refused: nothing was taken
                self._reject("PS", ack)
            self._settle(settle_s)
        except BaseException as e:
            self._after_failed_action(e)
            raise

    def _settle(self, settle_s: float = _SETTLE_S) -> None:
        """Wait out the settle time after an action the meter accepted (counted from its acknowledge)."""
        if self._settle_end is not None:
            self._settle_end = time.monotonic() + settle_s
            time.sleep(settle_s)
            self._settle_end = None

    def _hold_settle(self) -> KeyboardInterrupt | None:
        """After a failure: wait out the rest of the settle time of an action that may have run, however
        often Ctrl-C comes meanwhile (the first one that does is returned). Bounded by the settle time."""
        end, self._settle_end = self._settle_end, None
        held = None
        for _ in range(_HELD_INTERRUPTS * 4):
            if end is None or (left := end - time.monotonic()) <= 0:
                break
            try:
                time.sleep(left)
            except KeyboardInterrupt as e:
                held = held or e
        return held

    def _after_failed_action(self, error: BaseException) -> None:
        """A PS block failed or was interrupted after it may have reached the meter: let the meter settle
        undisturbed, stop whatever it is doing, find its speed again. The block is not sent again. A Ctrl-C
        that arrived during the settle is raised in place of any other error."""
        held = self._hold_settle()
        try:
            self._abort()
        except KeyboardInterrupt as e:
            held = held or e                    # the drain finished; the resync still runs
        self._resync_after_failure()
        if held is not None and not isinstance(error, KeyboardInterrupt):
            raise held

    def _resync_after_failure(self) -> None:
        try:
            self.resync()
        except Exception as e:                  # the failure being handled is the one to report
            log.warning("%s: resync failed: %s", self._who, e)

    def _transact(self, name: str, wire: bytes, reply: Reply, timeout_s: float | None = None,
                  retry_rejected: bool = False, retry_unanswered: bool | None = None,
                  single_resend: bool = False) -> bytes:
        """`retry_rejected`: resend after acknowledge 1, 3 or 4. `retry_unanswered` (default: the same):
        also resend, after ESC, when no acknowledge comes within 2 s. Seen on the bench: the meter now and
        then misses part of a command (it then waits for the rest, or refuses it glued to the next one)."""
        if timeout_s is None:
            timeout_s = _SCREEN_DEADLINE_S if reply is Reply.SCREEN else _REPLY_DEADLINE_S
        if single_resend:
            retry_rejected, retry_unanswered = False, True      # its own policy, below
        if retry_unanswered is None:
            retry_unanswered = retry_rejected
        self._reply_kind, self._reply_acked, self._reply_started = reply, False, False
        self._reply_parts = _block_parts(name) if reply is Reply.BLOCKS else ()
        settles = name.split(" ")[0] in _SETTLING_COMMANDS
        if settles:
            self._settle_end = None
        try:
            deadline = time.monotonic() + timeout_s
            ack = self._send_or_none(wire, deadline, retry_unanswered, settles)
            for pause in _RETRY_PAUSES_S[:1] if single_resend else _RETRY_PAUSES_S if retry_rejected else ():
                if ack is None:
                    self._abort()               # ESC clears the half command the meter is holding
                elif single_resend and ack == 1:
                    self._abort()               # the one resend of a stop download goes after ESC on either trigger
                elif ack not in _RETRIED_ACKS or single_resend:
                    break
                time.sleep(pause)
                self._port.reset_input_buffer()
                deadline = time.monotonic() + timeout_s
                ack = self._send_or_none(wire, deadline, retry_unanswered, settles)
            if ack is None:
                raise self._silent()
            self._reply_acked = True
            if ack:
                self._settle_end = None             # refused: it did nothing
                self._reject(name, ack)
            if reply is Reply.ACK:
                if settles:
                    self._settle()
                return b""
            readers = {Reply.LINE: self._read_line, Reply.BLOCKS: self._read_blocks,
                       Reply.SETUP: self._read_setup, Reply.SCREEN: self._read_screen}
            return readers[reply](deadline)
        except FlukeRejected:
            raise                               # a complete exchange: nothing is left running
        except BaseException as e:
            # Silence after the command means no reply is coming; anything else (Ctrl-C, a bad reply, the
            # deadline) may have left one running, and a screen may not have sent its first byte yet.
            silent = isinstance(e, ScopeTimeout) and not self._reply_acked
            held = self._hold_settle() if settles else None        # DS and RI may have run: no ESC yet
            try:
                self._abort(reply=None if silent else self._reply_kind, started=self._reply_started,
                            acked=self._reply_acked)
            except KeyboardInterrupt as interrupt:
                if not settles:
                    raise
                held = held or interrupt        # the drain finished; the resync still runs
            if settles:
                self._resync_after_failure()        # the reset may have changed the meter's speed
                if held is not None and not isinstance(e, KeyboardInterrupt):
                    raise held
            raise

    def _send_or_none(self, wire: bytes, deadline: float, unanswered_is_none: bool,
                      settles: bool = False) -> int | None:
        if not unanswered_is_none:
            return self._send(wire, deadline, settles)
        try:
            return self._send(wire, min(deadline, time.monotonic() + _CONFIRM_S), settles)
        except ScopeTimeout:
            return None

    def _send(self, wire: bytes, deadline: float, settles: bool = False) -> int:
        if self._port.in_waiting:
            log.debug("%s: dropping %d stray bytes", self._who, self._port.in_waiting)
            self._port.reset_input_buffer()
        command = _XON + wire
        for i in range(len(command)):
            if i:
                time.sleep(_CHAR_GAP_S)
            if settles and i == len(command) - 1:
                try:
                    self._port.write(command[i:i + 1])
                finally:
                    # The CR may be heard even if the write fails or we hear no more: the settle counts from the
                    # end of the write, or from its failure.
                    self._settle_end = time.monotonic() + _SETTLE_S
            else:
                self._port.write(command[i:i + 1])
        return self._read_ack(deadline)

    def _abort(self, quiet_s: float = _QUIET_S, *, reply: Reply | None = None, started: bool = True,
               acked: bool = True, limit_s: float | None = None) -> None:
        """Send ESC, then drop everything until the line is quiet. A real 123 ignores ESC during a waveform
        or screen transfer and sends it to the end (about 1 s for QW 11 at 19200 baud, up to 20 s for QP, which
        pauses up to about 1 s between bands), and does not hear commands until it has.

        `reply` is the kind of reply in progress and `started` whether any byte after its acknowledge has
        arrived (`acked`: whether the acknowledge has been read). A QP can be silent for up to 15 s before its
        first payload byte, so quiet before that byte is not the end of the transfer: wait for it first.
        Everything is under one deadline (`limit_s`, or else long enough for a whole screen). Never hides the
        original error.

        Ctrl-C does not cut the drain short, as in `close()`: the first one is held, the drain goes on under
        its original deadline (at most `_HELD_INTERRUPTS` more are absorbed), and then it is raised."""
        held: list[KeyboardInterrupt] = []

        def hold(call: Callable[..., Any], *args: Any) -> Any:
            while True:
                try:
                    return call(*args)
                except KeyboardInterrupt as e:
                    held.append(e)
                    if len(held) > _HELD_INTERRUPTS:
                        raise held[0] from None

        def read_for(limit_s: float, size: int) -> bytes | None:
            """One read lasting at most `limit_s`; None when Ctrl-C cut it (or setting its timeout) short, so
            the caller works out the time left again before trying again."""
            try:
                self._port.timeout = limit_s
                return self._port.read(size)
            except KeyboardInterrupt as e:
                held.append(e)
                if len(held) > _HELD_INTERRUPTS:
                    raise held[0] from None
                return None

        try:
            hold(self._port.write, _ESC + _XON)     # ESC first: it also ends the wait for a PS block
            deadline = time.monotonic() + (_ABORT_LIMIT_S if limit_s is None else limit_s)
            if reply is Reply.SCREEN and not started:
                self._await_screen_start(deadline, acked, read_for)
            while (left := deadline - time.monotonic()) > 0:
                data = read_for(min(quiet_s, left), 4096)   # each read returns what arrived in that time
                if data is not None and not data:
                    break
            hold(self._port.reset_input_buffer)
        except Exception as e:
            log.warning("%s: abort failed: %s", self._who, e)
        if held:
            raise held[0]

    def _await_screen_start(self, deadline: float, acked: bool,
                            read_for: Callable[[float, int], bytes | None]) -> None:
        """Read until the first payload byte of a screen reply, for at most `_SCREEN_FIRST_BYTE_S`. If the
        acknowledge has not been read, its two bytes come first."""
        window = min(deadline, time.monotonic() + _SCREEN_FIRST_BYTE_S)
        wanted = 1 if acked else 3
        while wanted > 0 and (left := window - time.monotonic()) > 0:
            got = read_for(left, 1)
            if got is None:
                continue                        # cut short by Ctrl-C: again, with the time left
            if not got:
                return                          # the window is over: nothing is coming
            wanted -= len(got)

    def _reject(self, name: str, ack: int) -> NoReturn:
        word = None
        if name != "ST":
            time.sleep(_STATUS_PAUSE_S)
            try:
                word = int(self._transact("ST", b"ST\r", Reply.LINE))
            except (DsoError, OSError, ValueError) as e:
                log.warning("%s: could not read the error word: %s", self._who, e)
        raise FlukeRejected(name, ack, word, _explain(name, ack, word))

    # ---- replies ----------------------------------------------------------------------------------

    def _silent(self) -> ScopeTimeout:
        return ScopeTimeout(f"{self._who} stopped responding")

    def _wait(self, deadline: float, limit_s: float | None = None) -> None:
        """Set the port's timeout for the next read: `limit_s`, but never past the deadline."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise self._silent()
        self._port.timeout = remaining if limit_s is None else min(limit_s, remaining)

    def _wire_s(self, size: int) -> float:
        return _READ_BASE_S + size * 10 / self._port.baudrate     # 8N1: 10 wire bits per byte

    def _read(self, size: int, deadline: float, limit_s: float | None = None) -> bytes:
        self._wait(deadline, limit_s or self._wire_s(size))
        data = self._port.read(size)
        self._reply_started = self._reply_started or bool(data)
        if len(data) != size:
            raise self._silent()
        return data

    def _read_ack(self, deadline: float, skip: bytes = b"") -> int:
        """`skip`: bytes that may come before the acknowledge and are not part of it (flow control)."""
        self._wait(deadline)                    # some actions take a while to be acknowledged
        ack = self._port.read(2)
        while skip and ack and ack[:1] in skip:
            self._wait(deadline)
            ack = ack[1:] + self._port.read(1)
        if not ack:
            raise self._silent()
        if len(ack) != 2 or not ack[:1].isdigit() or ack[1:] != b"\r":
            raise ProtocolError(f"{self._who} sent an invalid acknowledge {ack!r}")
        return int(ack[:1])

    def _read_line(self, deadline: float) -> bytes:
        self._wait(deadline, self._wire_s(256))
        line = self._port.read_until(b"\r", size=512)
        self._reply_started = self._reply_started or bool(line)
        if not line:
            raise self._silent()
        if not line.endswith(b"\r"):
            raise ProtocolError(f"{self._who} sent an incomplete line")
        time.sleep(_PAUSE_S)
        return line[:-1]

    def _read_blocks(self, deadline: float) -> bytes:
        """The blocks of a `QW` reply, read in the order that request asked for. A block's header byte is
        checked against the kind of block it is before a single byte of its length is waited for, because the
        byte does not say how wide that length is: a 190 answers header byte 144 for an administration block
        and for a sample block, at 2 bytes and at 4 (appendix F, ruling R6). A byte the expected kind never
        carries is refused naming it, rather than read at the wrong width and looked for again later."""
        widths = waveform_framing(self.profile.framing)
        parts = self._reply_parts
        out = bytearray()
        for index, kind in enumerate(parts):
            head = self._read(3, deadline)        # `#0` and the block's header byte
            if head[:2] != b"#0":
                raise ProtocolError("Fluke returned an invalid waveform block header")
            headers = widths.admin_headers if kind == "administration" else widths.sample_headers
            if head[2] not in headers:
                other = "sample" if kind == "administration" else "administration"
                if head[2] in (widths.sample_headers if other == "sample" else widths.admin_headers) \
                        and len(parts) > 1 and not index:
                    # The byte is one the other kind of block carries, and both were asked for: the meter has
                    # answered with one block instead of two, which is what that reads as.
                    raise ProtocolError(f"{self._who} sent only part of the waveform it was asked for: it "
                                        f"started with its {other} block")
                raise ProtocolError(f"Fluke waveform {kind} block header byte {head[2]} is not one framing "
                                    f"{widths.name!r} returns for {'an' if kind[0] in 'aeiou' else 'a'} "
                                    f"{kind} block")
            width = widths.admin_length_bytes if kind == "administration" else widths.sample_length_bytes
            field = self._read(width, deadline)
            length = int.from_bytes(field, "big")
            if kind == "sample" and length > MAX_SAMPLE_BLOCK_BYTES:
                # Named before it is read: a 190 sample length is four bytes, and `read()` would allocate
                # whatever it says. A 123's two-byte length cannot reach this bound, so its reads are unchanged.
                raise ProtocolError(f"{self._who} announced a waveform sample block of {length} bytes, more "
                                    f"than the {MAX_SAMPLE_BLOCK_BYTES} any documented sample format holds")
            out += head + field
            out += self._read(length + 1, deadline)     # data and checksum
            separator = self._read(1, deadline)   # `,` before the next block, CR after the last one
            if index + 1 < len(parts) and separator != b",":
                raise ProtocolError(f"{self._who} sent only part of the waveform it was asked for: its "
                                    f"{parts[index + 1]} block is missing")
            out += separator
        payload = bytes(out)
        # The same reading checked again whole: checksums, the separator and the terminator.
        split_waveform(payload, framing=self.profile.framing, parts=parts)
        return payload

    def _read_setup(self, deadline: float) -> bytes:
        out = bytearray(self._read(2, deadline))
        if out != b"#0":
            raise ProtocolError("Fluke setup reply does not start with #0")
        last = False
        while not last:
            head = self._read(4, deadline)
            if head[0] not in (0x20, 0xA0):
                raise ProtocolError("Fluke setup reply has an invalid node header")
            out += head + self._read(int.from_bytes(head[2:], "big") + 1, deadline)
            last = head[0] == 0xA0
        out += self._read(1, deadline)
        payload = bytes(out)
        parse_setup(payload)                    # checksums and the final CR
        return payload

    def _read_screen(self, deadline: float) -> bytes:
        """Read a `QP` reply according to `profile.screen_encoding`: block-transferred FBRLE2D (`0\\r` per `#0`
        block, 190 reference p. 38) or Epson raster graphics (walked command by command)."""
        if self.profile.screen_encoding == "fbrle2d":
            return self._read_screen_blocks(deadline)
        out = bytearray()

        def take(size: int, limit_s: float | None = None) -> bytes:
            try:
                data = self._read(size, deadline, limit_s)
            except ScopeTimeout as e:
                raise ProtocolError(f"{self._who}: screen transfer incomplete "
                                    f"({len(out)} bytes arrived)") from e
            out.extend(data)
            return data

        prefix_error = "Fluke screen reply does not start with its length and a comma"
        byte = take(1, _SCREEN_FIRST_BYTE_S)
        while byte != b",":
            if not byte.isdigit() or len(out) > 10:
                raise ProtocolError(prefix_error)
            byte = take(1)
        if len(out) == 1:
            raise ProtocolError(prefix_error)
        while True:
            byte = take(1)
            if byte in (b"\r", b"\n"):
                continue
            if byte == b"\x0c":                  # at a command boundary: FF, ESC @ is the footer
                if take(2) == b"\x1b@":
                    return bytes(out)
            elif byte == _ESC:
                command = take(1)
                if command == b"@":              # reset
                    continue
                if command == b"3":              # line spacing, one argument
                    take(1)
                    continue
                if command == b"*":              # ESC * m nL nH: one raster band
                    head = take(3)
                    columns = head[1] + 256 * head[2]
                    if columns:
                        take(columns)
                    continue
            raise ProtocolError(f"Fluke screen reply has unexpected bytes before byte {len(out)}")

    def _read_screen_blocks(self, deadline: float) -> bytes:
        """Read a block-transferred `QP 0,<fmt>,B` screen dump (190 reference pp. 36-38, bench-verified on a
        Fluke 190-202 `V11.46`): `<total_bytes>,`, then request each `#0` block with `0\\r` until the last
        block (header bit 7 set), verifying every block checksum and total length."""
        prefix = bytearray()
        prefix_error = "Fluke screen reply does not start with its length and a comma"
        try:
            byte = self._read(1, deadline, _SCREEN_FIRST_BYTE_S)
            while byte != b",":
                if not byte.isdigit() or len(prefix) >= 10:
                    raise ProtocolError(prefix_error)
                prefix.extend(byte)
                byte = self._read(1, deadline)
        except ScopeTimeout as e:
            raise ProtocolError(f"{self._who}: screen transfer incomplete "
                                f"({len(prefix)} bytes arrived)") from e
        if not prefix:
            raise ProtocolError(prefix_error)
        expected_total = int(prefix.decode("ascii"))
        if expected_total <= 0 or expected_total > MAX_SAMPLE_BLOCK_BYTES:
            raise ProtocolError(f"{self._who} announced an invalid screen transfer length ({expected_total} bytes)")

        payload = bytearray()
        write_timeout = self._port.write_timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProtocolError(f"{self._who}: screen transfer incomplete ({len(payload)} bytes arrived)")
            self._port.write_timeout = min(write_timeout, remaining)
            try:
                self._port.write(b"0\r")
            finally:
                self._port.write_timeout = write_timeout
            try:
                ack = self._read_ack(deadline)
                if ack:
                    raise ProtocolError(f"{self._who} rejected screen block request (acknowledge {ack})")
                head = self._read(5, deadline)
            except ScopeTimeout as e:
                raise ProtocolError(f"{self._who}: screen transfer incomplete "
                                    f"({len(payload)} bytes arrived)") from e
            if head[:2] != b"#0":
                raise ProtocolError("Fluke returned an invalid screen block header")
            last = bool(head[2] & 0x80)
            block_len = int.from_bytes(head[3:5], "big")
            if len(payload) + block_len > expected_total:
                raise ProtocolError(f"{self._who} sent more screen bytes than announced ({expected_total})")
            try:
                tail = self._read(block_len + 2, deadline)
            except ScopeTimeout as e:
                raise ProtocolError(f"{self._who}: screen transfer incomplete "
                                    f"({len(payload)} bytes arrived)") from e
            body = tail[:block_len]
            if (sum(body) & 0xFF) != tail[block_len]:
                raise ProtocolError("Fluke screen block checksum mismatch")
            if tail[block_len + 1:] != b"\r":
                raise ProtocolError("Fluke screen block is missing its CR terminator")
            payload.extend(body)
            if last:
                break
        if len(payload) != expected_total:
            raise ProtocolError(f"{self._who}: screen transfer length mismatch "
                                f"({len(payload)} bytes arrived, expected {expected_total})")
        return bytes(payload)

    # ---- baud rate --------------------------------------------------------------------------------

    def _identify(self, baud: int) -> str:
        self._port.baudrate = baud
        self._abort(_PAUSE_S)                    # a dead session's leftovers; short, as every open does this
        line = self._transact("ID", b"ID\r", Reply.LINE, _PROBE_S, retry_rejected=True,
                              retry_unanswered=False)             # silent: perhaps the other speed
        self._confirmed_baud, self._uncertain = baud, False
        return line.decode("ascii", "replace")

    def _find(self) -> str:
        """The ID, from a meter at 1200 baud or left at the transfer speed by an interrupted session; at its
        one speed, for a meter that has one."""
        failure: Exception | None = None
        speeds = self._speeds_to_try((DEFAULT_BAUD, self._transfer_baud, TRANSFER_BAUD))
        for baud in speeds:
            try:
                return self._identify(baud)
            except FlukeRejected:
                raise                            # it answered, so this is its speed
            except (ProtocolError, ScopeTimeout) as e:
                failure = e
        if len(speeds) > 1:
            named = ", ".join(map(str, speeds[:-1])) + f" or {speeds[-1]}"
        else:
            named = str(speeds[0])                              # a meter with one speed is missed at one speed
        raise ScopeTimeout(f"{self._who} does not answer at {named} baud: {failure}") from failure

    def _switch_baud(self, baud: int) -> None:
        self._requested_baud = baud
        self._uncertain, self._recovery_failed = True, False     # before the write: it, or its acknowledge, may be lost
        command = f"PC {baud}"
        try:
            # A real 123 now and then refuses a good PC with acknowledge 1 (seen on PC 1200 at close, which
            # left the meter at 19200); a refused PC changed nothing, so asking again is safe.
            self._transact(command, command.encode("ascii") + b"\r", Reply.ACK, _PROBE_S, retry_rejected=True,
                           retry_unanswered=False)          # silent: it may have switched; _recover finds out
        except FlukeRejected:
            self._uncertain = False              # refused: the meter has not changed speed
            raise
        self._port.baudrate = baud
        time.sleep(_PAUSE_S)
        self._port.reset_input_buffer()
        self._confirm_speed()
        self._confirmed_baud, self._uncertain = baud, False

    def _confirm_speed(self) -> None:
        """Prove the new speed with IS before anything else is sent. Seen on the bench about once in 15
        switches: the first commands at the new speed were refused with acknowledge 1, then one went
        unanswered, and only ESC brought the meter back. So each failed try ends with ESC."""
        failure: Exception | None = None
        for pause in (0.0, *_RETRY_PAUSES_S):
            time.sleep(pause)
            try:
                ack = self._send(b"IS\r", time.monotonic() + _CONFIRM_S)
                if ack == 0:
                    self._read_line(time.monotonic() + _PROBE_S)
                    return
                failure = ProtocolError(f"acknowledge {ack} to IS")
            except (ScopeTimeout, ProtocolError) as e:
                failure = e
            self._abort(_PAUSE_S)
        raise ScopeTimeout(f"{self._who} does not answer properly at {self._port.baudrate} baud "
                           f"after the speed change: {failure}") from failure

    def _set_baud(self, baud: int) -> None:
        """Ask the meter for a speed and follow it there. A meter with one speed is never asked: `PC` is not
        used with it, and every caller already knows the meter is at the only speed it has."""
        if self._fixed_baud:
            if baud != self._power_on_baud:
                log.warning("%s: asked for %d baud, which a %s has no way to change to",
                            self._who, baud, self.profile.display_name)
            return
        try:
            self._switch_baud(baud)
        except BaseException:
            if self._uncertain:
                self._recover()
            raise

    def _recover(self) -> None:
        """The meter's speed is unknown: find it, and bring it back to the speed this session opened the port
        at. An ID that goes unanswered is asked once more, after ESC (the meter now and then misses a command),
        before the next speed. A meter with one speed is looked for at that speed and only that speed: it has
        no `PC`, so nothing this link sent could have left it anywhere else."""
        speeds = self._speeds_to_try((self._confirmed_baud, self._requested_baud, self._power_on_baud))
        for baud in dict.fromkeys(speed for speed in speeds if speed):
            for _ in range(2):
                try:
                    self._identify(baud)
                except (DsoError, OSError):
                    continue
                if baud != self._power_on_baud:    # a reply at 1200 proves it is there: nothing more to send
                    try:
                        self._switch_baud(self._power_on_baud)
                    except (DsoError, OSError) as e:
                        log.warning("%s: could not confirm the meter at %d baud: %s",
                                    self._who, self._power_on_baud, e)
                return
        log.warning("%s: the meter does not answer; it may not be at %d baud",
                    self._who, self._power_on_baud)
        self._recovery_failed = True
