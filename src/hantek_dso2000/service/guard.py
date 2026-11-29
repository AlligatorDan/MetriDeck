"""TransferGuard: a Transport wrapper that lets the next holder start from a clean scope."""
from __future__ import annotations

import logging
import re

from .. import hardware as hw
from ..errors import DsoError, ScopeTimeout
from ..transport import Transport
from ..waveform import drain_transfer, parse_header

_log = logging.getLogger("hantek_dso2000.service")
_DEPTH_WRITE = re.compile(r"^:?ACQ(?:UIRE)?:POIN(?:TS)?\s+\S+", re.I)
_RUN_WRITE = re.compile(r"^:?RUN(?:NING)?\s+\S+", re.I)
_WAVE_QUERY = re.compile(r"^:?PRIV(?:ATE)?:WAV(?:EFORM)?:DATA:ALL\?$", re.I)
_DEPTH_QUERY = ":ACQuire:POINts?"
_DEPTH_RETRIES = 3
STALL_S = 10.0                  # a drain gives up after this long without a data packet


class TransferGuard:
    def __init__(self, inner: Transport):
        self.inner = inner
        self.reset()

    def reset(self) -> None:
        self.unread_reply = False
        self.pending_transfer = False
        self.baseline_depth: int | None = None
        self._wave_query = False       # the unread reply is a waveform packet
        self._before = False           # pending_transfer before that query

    @property
    def timeout_ms(self) -> int:
        return self.inner.timeout_ms

    @timeout_ms.setter
    def timeout_ms(self, value: int) -> None:
        self.inner.timeout_ms = value

    def _depth(self) -> int:
        return int(float(self.inner.query(_DEPTH_QUERY)))

    def write(self, cmd: str) -> None:
        c = cmd.strip()
        depth_write = _DEPTH_WRITE.match(c) is not None
        if self.pending_transfer and (depth_write or _RUN_WRITE.match(c)):
            self._finish_transfer(c, STALL_S)
        if self.baseline_depth is None and depth_write:
            self.baseline_depth = self._depth()
        self.inner.write(cmd)
        head = c.split(" ", 1)[0]
        if head.endswith("?"):
            self.unread_reply = True
            self._wave_query = _WAVE_QUERY.match(c) is not None
            if self._wave_query:
                self._before = self.pending_transfer
                self.pending_transfer = True    # until the reply shows otherwise

    def _finish_transfer(self, cmd: str, stall_s: float) -> None:
        """Read the rest of a part-read transfer before `cmd` (a depth or :RUNning write) is forwarded.

        After a depth change the old transfer's packets keep coming and can be read to the end, but a run-cycle
        before then jams the unit (empty packets only) until that transfer's own depth is set and run-cycled;
        reopening USB is no reliable cure (probe 10, docs/hardware-notes.md s.8). drain_transfer reads up to each packet's own total, so
        it finishes the old transfer whatever the depth is now. A drain that fails is logged, not raised: the
        write is forwarded anyway (nothing better is possible) and not retried at lock end."""
        try:
            if self.unread_reply:
                try:
                    self.read_raw()    # via the guard: a final waveform packet clears pending_transfer
                except ScopeTimeout:
                    pass
            if self.pending_transfer:
                n = drain_transfer(self.inner, stall_s)
                _log.info("finished an abandoned transfer before %s (%d packets)", cmd, n)
        except DsoError as e:
            _log.warning("could not finish an abandoned transfer before %s: %s; forwarding it anyway (the "
                         "client asked), but a run-cycle with the old transfer unfinished may jam the scope", cmd, e)
        finally:
            self.unread_reply = False
            self._wave_query = False
            self.pending_transfer = False

    def write_raw(self, data: bytes) -> None:
        self.inner.write_raw(data)

    def read_raw(self) -> bytes:
        was_wave = self._wave_query
        pkt = self.inner.read_raw()
        self.unread_reply = False
        self._wave_query = False
        if was_wave:
            try:
                h = parse_header(pkt)
            except DsoError:
                return pkt
            self.pending_transfer = (self._before if h.empty
                                     else h.offset + len(pkt) - hw.HEADER_LEN < h.total)
        return pkt

    def query(self, cmd: str) -> str:
        # a query that times out after its write leaves the reply in flight: recover() must discard it
        self.unread_reply = True
        reply = self.inner.query(cmd)
        self.unread_reply = False
        return reply

    def close(self) -> None:
        self.inner.close()

    def recover(self, stall_s: float = STALL_S, *, restore_depth: bool = True) -> list[str]:
        """Discard an unread reply, drain a part-read transfer and (if `restore_depth`) restore the depth
        changed since the last reset - but not after a failed drain (docs/hardware-notes.md s.8). Never raises
        DsoError; always resets."""
        actions: list[str] = []
        try:
            if self.unread_reply:
                try:
                    self.read_raw()      # via the guard, so a final waveform packet clears pending_transfer
                except ScopeTimeout:
                    pass
                except DsoError as e:
                    _log.warning("could not discard unread reply: %s", e)
                actions.append("discarded unread reply")
                self.unread_reply = False
            drained = True
            if self.pending_transfer:
                try:
                    n = drain_transfer(self.inner, stall_s)
                    actions.append(f"drained transfer ({n} packets)")
                except DsoError as e:
                    drained = False
                    _log.warning("could not drain abandoned transfer: %s", e)
            if restore_depth and self.baseline_depth is not None and not drained:
                # a depth change with the old transfer unfinished jams the scope on the next run-cycle
                _log.warning("not restoring depth %d: the abandoned transfer couldn't be finished",
                             self.baseline_depth)
            elif restore_depth and self.baseline_depth is not None:
                try:
                    if self._depth() != self.baseline_depth:
                        restored = False
                        for _ in range(_DEPTH_RETRIES):
                            self.inner.write(f":ACQuire:POINts {self.baseline_depth}")
                            if self._depth() == self.baseline_depth:
                                restored = True
                                break
                        if restored:
                            actions.append(f"restored depth {self.baseline_depth}")
                        else:
                            _log.warning("could not restore depth %d (still at %d)",
                                         self.baseline_depth, self._depth())
                except (DsoError, ValueError) as e:
                    _log.warning("could not restore depth: %s", e)
        finally:
            self.reset()
        return actions
