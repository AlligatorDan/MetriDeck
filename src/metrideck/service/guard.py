"""TransferGuard: a Transport wrapper that lets the next holder start from a clean scope."""
from __future__ import annotations

import logging
import re

from .. import hardware as hw
from ..errors import DsoError, ScopeTimeout
from ..parsing import _to_bool
from ..transport import Transport
from ..waveform import drain_transfer, parse_header

_log = logging.getLogger("metrideck.service")
_DEPTH_WRITE = re.compile(r"^:?ACQ(?:UIRE)?:POIN(?:TS)?\s+\S+", re.I)
_RUN_WRITE = re.compile(r"^:?RUN(?:NING)?\s+\S+", re.I)
_WAVE_QUERY = re.compile(r"^:?PRIV(?:ATE)?:WAV(?:EFORM)?:DATA:ALL\?$", re.I)
_PANEL_WRITE = re.compile(r"^:?MEAS(?:ure)?:ENAB(?:le)?\s+(ON|1)\s*$", re.I)
_GEN_WRITE = re.compile(r"^:?DDS:(?!SWIT(?:CH)?\s+(?:OFF|0)\s*$)\S+\s+\S", re.I)
_GEN_QUERY = ":DDS:SWITch?"
_DEPTH_QUERY = ":ACQuire:POINts?"
_PANEL_QUERY = ":MEASure:ENABle?"
_DEPTH_RETRIES = 3
STALL_S = 10.0                  # a drain gives up after this long without a data packet


class TransferGuard:
    def __init__(self, inner: Transport):
        self.inner = inner
        self.reset()

    def reset(self) -> None:
        self.unread_reply = False
        self.pending_transfer = False
        # The acquisition depth and the measurement panel as this holder found them when it first changed
        # either. `Scope.measure` turns the measurement panel on when it was off and switches it back off
        # again; a holder that dies mid-measurement - Ctrl-C most of all, since its connection is dropped
        # the moment a request is interrupted - has no connection left to write the restore over, and a
        # scope left with the panel on is what the next holder meets. `recover` puts both back for this
        # holder only: `reset` drops the baselines when that holder's session ends, so what the next holder
        # leaves is its own, never undone. A clean bye is the same as for depth: a panel left on on purpose
        # is left alone (see `server._cleanup`).
        self.baseline_depth: int | None = None
        self.baseline_panel: bool | None = None
        # This holder switched the generator on, or changed its settings. If it dies, `recover` switches the
        # generator off: nobody else would put it back.
        self.used_generator = False
        self._wave_query = False       # the unread reply is a waveform packet
        self._before = False           # pending_transfer before that query

    def take_over(self, dead: TransferGuard) -> None:
        """This connection replaces one that was lost: what its holder left undone there is still to be done here. Not
        on another scope."""
        name, here = getattr(dead.inner, "resource_name", None), getattr(self.inner, "resource_name", None)
        if name != here:
            _log.warning("%s is used instead of %s: what was left undone there stays undone", here, name)
            return
        for state in ("unread_reply", "pending_transfer", "baseline_depth", "baseline_panel", "used_generator"):
            setattr(self, state, getattr(dead, state))

    @property
    def lost(self) -> bool:
        """The connection is dead: nothing gets through it any more (see `VisaTransport`)."""
        return bool(getattr(self.inner, "lost", False))

    @property
    def timeout_ms(self) -> int:
        return self.inner.timeout_ms

    @timeout_ms.setter
    def timeout_ms(self, value: int) -> None:
        self.inner.timeout_ms = value

    def _depth(self) -> int:
        return int(float(self.inner.query(_DEPTH_QUERY)))

    def _panel(self) -> bool:
        return _to_bool(self.inner.query(_PANEL_QUERY))

    def write(self, cmd: str) -> None:
        c = cmd.strip()
        depth_write = _DEPTH_WRITE.match(c) is not None
        if self.pending_transfer and (depth_write or _RUN_WRITE.match(c)):
            self._finish_transfer(c, STALL_S)
        panel_write = _PANEL_WRITE.match(c) is not None
        if self.unread_reply and (self.baseline_depth is None and depth_write
                                  or self.baseline_panel is None and panel_write):
            self._discard_unread()          # or it would be taken for the depth or the panel
        if self.baseline_depth is None and depth_write:
            self.baseline_depth = self._depth()
        if self.baseline_panel is None and panel_write:
            self.baseline_panel = self._panel()
        if _GEN_WRITE.match(c):
            self.used_generator = True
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

    def _discard_unread(self) -> None:
        try:
            self.read_raw()                 # via the guard: a final waveform packet clears pending_transfer
        except ScopeTimeout:
            pass                            # it is not coming
        except DsoError:
            if self.lost:                   # or every new connection would begin with this, and be lost by it
                self.unread_reply = False
            raise
        self.unread_reply = False
        self._wave_query = False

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
        if self.unread_reply:
            self._discard_unread()          # the answer to an earlier question is not the answer to this one
        # a query that times out after its write leaves the reply in flight: recover() must discard it
        self.unread_reply = True
        reply = self.inner.query(cmd)
        self.unread_reply = False
        return reply

    def close(self) -> None:
        self.inner.close()

    def _generator_off(self, actions: list[str]) -> None:
        try:
            for _ in range(_DEPTH_RETRIES):
                if not _to_bool(self.inner.query(_GEN_QUERY)):
                    return
                self.inner.write(":DDS:SWITch OFF")
                if not _to_bool(self.inner.query(_GEN_QUERY)):
                    actions.append("switched the generator off")
                    return
            _log.error("could not switch the generator off: it is still on")
        except DsoError as e:
            _log.error("could not switch the generator off, it may still be on: %s", e)

    def recover(self, stall_s: float = STALL_S, *, restore_depth: bool = True,
                restore_panel: bool = True, generator_off: bool = True) -> list[str]:
        """Discard an unread reply, drain a part-read transfer, switch the generator off if this holder used it,
        restore the depth and the measurement panel changed since the last reset (each skipped by its own flag) -
        but not the depth after a failed drain (docs/hardware-notes.md s.8). Never raises DsoError; always resets."""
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
            if generator_off and self.used_generator:
                self._generator_off(actions)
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
            if restore_panel and self.baseline_panel is not None:
                # The panel is what the next holder meets, so this write is read back and retried like the
                # depth one: the scope drops a setting write now and then, and "restored" is only said once
                # the scope agrees. Out of retries it is reported as a failure, not as an action.
                try:
                    want = "ON" if self.baseline_panel else "OFF"
                    if self._panel() != self.baseline_panel:
                        restored = False
                        for _ in range(_DEPTH_RETRIES):
                            self.inner.write(f":MEASure:ENABle {want}")
                            if self._panel() == self.baseline_panel:
                                restored = True
                                break
                        if restored:
                            actions.append(f"restored measurement panel {want.lower()}")
                        else:
                            _log.warning("could not restore measurement panel %s (still at %s)",
                                         want.lower(), "on" if self._panel() else "off")
                except (DsoError, ValueError) as e:
                    _log.warning("could not restore the measurement panel: %s", e)
        finally:
            self.reset()
        return actions
