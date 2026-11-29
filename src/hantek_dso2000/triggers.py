"""Typed trigger-mode methods (pulse, slope, timeout, interval, runt, video, pattern, UART, LIN, CAN, I2C, SPI).

Every method validates all of its arguments against the settings table before anything is sent, then
writes the sub-settings (read back and retried like every setter) and switches the mode last, so the
trigger is never live half-configured. Omitted arguments keep the scope's current value.
"""
from __future__ import annotations

from typing import Sequence

from .features import (BUS_DATA_INDEXES, FEATURES, PATTERN_LEVELS, TRIGGER_MODES, VIDEO_LINES, HOLDOFF_RANGE,
                       Setting)
from .parsing import _friendly, _parse_source, _to_float

T = ":TRIGger"

# mode -> (argument name, table header) in the order they are written. "data" rows of CAN/LIN/IIC are
# indexed: the argument is a list of bytes written to HEADER#0, #1, ...
MODE_ROWS: dict[str, list[tuple[str, str]]] = {
    "pulse": [("source", f"{T}:PULSe:SOURce"), ("polarity", f"{T}:PULSe:POLarity"), ("when", f"{T}:PULSe:WHEN"),
              ("width", f"{T}:PULSe:WIDth"), ("level", f"{T}:PULSe:LEVel")],
    "slope": [("source", f"{T}:SLOPe:SOURce"), ("polarity", f"{T}:SLOPe:POLarity"), ("when", f"{T}:SLOPe:WHEN"),
              ("time", f"{T}:SLOPe:WIDth"), ("high", f"{T}:SLOPe:ALEVel"), ("low", f"{T}:SLOPe:BLEVel")],
    "video": [("source", f"{T}:TV:SOURce"), ("polarity", f"{T}:TV:POLarity"), ("standard", f"{T}:TV:STANdard"),
              ("sync", f"{T}:TV:MODE"), ("line", f"{T}:TV:LINE"), ("level", f"{T}:VIDeo:LEVel")],
    "timeout": [("source", f"{T}:TIMeout:SOURce"), ("polarity", f"{T}:TIMeout:POLarity"),
                ("time", f"{T}:TIMeout:WIDth"), ("level", f"{T}:TIMeout:LEVel")],
    "interval": [("source", f"{T}:INTERVAl:SOURce"), ("edge", f"{T}:INTERVAl:SLOp"), ("when", f"{T}:INTERVAl:WHEN"),
                 ("time", f"{T}:INTERVAl:TIME"), ("level", f"{T}:INTERVAl:ALEVel")],
    "runt": [("source", f"{T}:UNDER_Am:SOURce"), ("polarity", f"{T}:UNDER_Am:POLarity"),
             ("when", f"{T}:UNDER_Am:WHEN"), ("time", f"{T}:UNDER_Am:TIME"), ("high", f"{T}:UNDER_Am:ALEVel"),
             ("low", f"{T}:UNDER_Am:BLEVel")],
    "pattern": [],
    "uart": [("source", f"{T}:UART:SOURce"), ("condition", f"{T}:UART:CONdition"), ("baud", f"{T}:UART:BAUd"),
             ("width", f"{T}:UART:WIDTh"), ("data", f"{T}:UART:DATA"), ("parity", f"{T}:UART:PARIty"),
             ("level", f"{T}:UART:ALEVel")],
    "lin": [("source", f"{T}:LIN:SOURce"), ("idle", f"{T}:LIN:IDLe"), ("baud", f"{T}:LIN:BAUd"),
            ("condition", f"{T}:LIN:CONdition"), ("id", f"{T}:LIN:ID"), ("data", f"{T}:LIN:DATA")],
    "can": [("source", f"{T}:CAN:SOURce"), ("idle", f"{T}:CAN:IDLe"), ("baud", f"{T}:CAN:BAUd"),
            ("condition", f"{T}:CAN:CONdition"), ("id", f"{T}:CAN:ID"), ("dlc", f"{T}:CAN:DLC"),
            ("data", f"{T}:CAN:DATA"), ("level", f"{T}:CAN:ALEVel")],
    "i2c": [("scl", f"{T}:IIC:SCL:SOURce"), ("sda", f"{T}:IIC:SDA:SOURce"), ("condition", f"{T}:IIC:CONdition"),
            ("address", f"{T}:IIC:ADDer"), ("data", f"{T}:IIC:DATA"), ("scl_level", f"{T}:IIC:ALEVel"),
            ("sda_level", f"{T}:IIC:BLEVel")],
    "spi": [("clk", f"{T}:SPI:SCL:SOURce"), ("data_source", f"{T}:SPI:SDA:SOURce"), ("edge", f"{T}:SPI:SCK"),
            ("width", f"{T}:SPI:WIDth"), ("data", f"{T}:SPI:DATA"), ("mask", f"{T}:SPI:MASK"),
            ("clk_level", f"{T}:SPI:ALEVel"), ("data_level", f"{T}:SPI:BLEVel")],
}
_PATTERN = f"{T}:PATTern:PATTern"
_INDEXED_BUS = {f"{T}:CAN:DATA": "CAN", f"{T}:LIN:DATA": "LIN", f"{T}:IIC:DATA": "IIC"}


def _int(reply: str) -> int:
    return int(round(_to_float(reply)))


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _prepare(mode: str, name: str, row: Setting, value):
    """Validate one argument. Returns (value to compare with the read-back, SCPI text to send, parser)."""
    what = f"{mode} trigger {name}"
    if row.kind == "enum":
        if "SOURce" in row.header:
            if value not in (1, 2) or isinstance(value, bool):
                raise ValueError(f"{what} must be channel 1 or 2, got {value!r}")
            return value, row.tokens[str(value)], _parse_source
        v = str(value).lower()
        if v not in row.tokens:
            raise ValueError(f"{what} must be one of {', '.join(row.tokens)}, got {value!r}")
        return v, row.tokens[v], _friendly(row.tokens)
    if not _is_number(value):
        raise ValueError(f"{what} must be a number, got {value!r}")
    if not row.lo <= value <= row.hi:
        raise ValueError(f"{what} {value:g} out of range {row.lo:g}..{row.hi:g}")
    if row.kind == "int":
        if value != int(value):
            raise ValueError(f"{what} must be a whole number, got {value!r}")
        return int(value), str(int(value)), _int
    return float(value), f"{float(value):.9g}", _to_float


class TriggerModes:
    """Mixed into Trigger. Needs self._q, self._apply and self._scope from _Group."""

    # ---- the modes ----
    def pulse(self, *, source: int | None = None, polarity: str | None = None, when: str | None = None,
              width: float | None = None, level: float | None = None) -> dict:
        """Trigger on a pulse whose width is equal / not_equal / greater / less than `width` (s)."""
        return self._mode("pulse", locals())

    def slope_time(self, *, source: int | None = None, polarity: str | None = None, when: str | None = None,
              time: float | None = None, high: float | None = None, low: float | None = None) -> dict:
        """Trigger on an edge whose transition time between `low` and `high` (V) compares to `time` (s)."""
        return self._mode("slope", locals())

    def timeout(self, *, source: int | None = None, polarity: str | None = None, time: float | None = None,
                level: float | None = None) -> dict:
        """Trigger when the signal stays on one side of `level` for longer than `time` (s)."""
        return self._mode("timeout", locals())

    def interval(self, *, source: int | None = None, edge: str | None = None, when: str | None = None,
                 time: float | None = None, level: float | None = None) -> dict:
        """Trigger when the time between consecutive `edge`s compares to `time` (s)."""
        return self._mode("interval", locals())

    def runt(self, *, source: int | None = None, polarity: str | None = None, when: str | None = None,
             time: float | None = None, high: float | None = None, low: float | None = None) -> dict:
        """Trigger on a pulse that crosses `low` but not `high` (V), with a width condition."""
        return self._mode("runt", locals())

    def video(self, *, source: int | None = None, polarity: str | None = None, standard: str | None = None,
              sync: str | None = None, line: int | None = None, level: float | None = None) -> dict:
        """Video (TV) trigger: standard ntsc|pal, sync all_lines|line|field1|field2|all_fields."""
        return self._mode("video", locals())

    def uart(self, *, source: int | None = None, condition: str | None = None, baud: int | None = None,
             width: int | None = None, data: int | None = None, parity: str | None = None,
             level: float | None = None) -> dict:
        """UART trigger: condition start|stop|data|parity_error|error; `data` must fit `width` (5-8 bits)."""
        return self._mode("uart", locals())

    def lin(self, *, source: int | None = None, idle: str | None = None, baud: int | None = None,
            condition: str | None = None, id: int | None = None, data: Sequence[int] | None = None) -> dict:
        """LIN trigger (up to 4 data bytes). The firmware's LIN level setting is broken, so it isn't offered."""
        return self._mode("lin", locals())

    def can(self, *, source: int | None = None, idle: str | None = None, baud: int | None = None,
            condition: str | None = None, id: int | None = None, dlc: int | None = None,
            data: Sequence[int] | None = None, level: float | None = None) -> dict:
        """CAN trigger: condition start|remote_id|data_id|error|ack_error, up to 4 data bytes."""
        return self._mode("can", locals())

    def i2c(self, *, scl: int | None = None, sda: int | None = None, condition: str | None = None,
            address: int | None = None, data: Sequence[int] | None = None, scl_level: float | None = None,
            sda_level: float | None = None) -> dict:
        """I2C trigger: 7-bit `address`, up to 8 data bytes."""
        return self._mode("i2c", locals())

    def spi(self, *, clk: int | None = None, data_source: int | None = None, edge: str | None = None,
            width: int | None = None, data: int | None = None, mask: int | None = None,
            clk_level: float | None = None, data_level: float | None = None) -> dict:
        """SPI trigger on a `width`-bit word (4-32); `data` and `mask` must fit the width."""
        return self._mode("spi", locals())

    def pattern(self, *, ch1: str | None = None, ch2: str | None = None) -> dict:
        """Pattern trigger: each channel high | low | any. An omitted channel keeps its current level."""
        for name, v in (("ch1", ch1), ("ch2", ch2)):
            if v is not None and str(v).lower() not in PATTERN_LEVELS:
                raise ValueError(f"pattern trigger {name} must be one of {', '.join(PATTERN_LEVELS)}, got {v!r}")
        rev = {tok: name for name, tok in PATTERN_LEVELS.items()}
        out: dict = {}
        if ch1 is not None or ch2 is not None:
            cur = (self._q(_PATTERN + "?").strip().upper().split(",") + ["X", "X"])[:2]
            want = [PATTERN_LEVELS[str(v).lower()] if v is not None else cur[i] for i, v in enumerate((ch1, ch2))]
            got = self._apply(_PATTERN, ",".join(want), lambda r: r.strip().upper(), "pattern trigger")
            parts = (got.split(",") + ["X", "X"])[:2]
            out = {"ch1": rev.get(parts[0], parts[0]), "ch2": rev.get(parts[1], parts[1])}
        out["mode"] = self._set_mode("pattern")
        return out

    # ---- shared ----
    @property
    def mode(self) -> str:
        return _friendly(TRIGGER_MODES)(self._q(f"{T}:MODE?"))

    @property
    def holdoff(self) -> float:
        return _to_float(self._q(f"{T}:HOLDoff?"))

    @holdoff.setter
    def holdoff(self, seconds: float) -> None:
        lo, hi = HOLDOFF_RANGE
        if not _is_number(seconds) or not lo <= seconds <= hi:
            raise ValueError(f"trigger holdoff must be {lo:g}..{hi:g} s, got {seconds!r}")
        self._apply(f"{T}:HOLDoff", float(seconds), _to_float, "trigger holdoff")

    def force(self) -> None:
        """Force one acquisition now, even if the trigger condition isn't met. The scope keeps running.

        Note: capture() starts a new acquisition, so it waits for a real trigger again; to always get a frame,
        use Auto sweep instead.
        """
        self._scope.transport.write(f"{T}:FORCe")

    def mode_settings(self, mode: str | None = None) -> dict:
        """Current settings of `mode` (default: the active mode), with friendly values."""
        mode = mode or self.mode
        if mode == "edge":
            return {"source": self.source, "level": self.level, "slope": self.slope}
        if mode == "pattern":
            parts = (self._q(_PATTERN + "?").strip().upper().split(",") + ["X", "X"])[:2]
            rev = {tok: name for name, tok in PATTERN_LEVELS.items()}
            return {"ch1": rev.get(parts[0], parts[0]), "ch2": rev.get(parts[1], parts[1])}
        out: dict = {}
        for name, header in MODE_ROWS[mode]:
            if header in _INDEXED_BUS:
                out[name] = [_int(self._q(FEATURES[f"{header}#{i}"].query_cmd))
                             for i in range(BUS_DATA_INDEXES[_INDEXED_BUS[header]])]
                continue
            row = FEATURES[header]
            reply = self._q(row.query_cmd)
            if row.kind == "enum":
                out[name] = _parse_source(reply) if "SOURce" in header else _friendly(row.tokens)(reply)
            else:
                out[name] = _int(reply) if row.kind == "int" else _to_float(reply)
        return out

    def _set_mode(self, mode: str) -> str:
        return self._apply(f"{T}:MODE", mode, _friendly(TRIGGER_MODES), "trigger mode", send=TRIGGER_MODES[mode])

    def _mode(self, mode: str, args: dict) -> dict:
        plan = []          # (output name, table key, compare value, send text, parser)
        for name, header in MODE_ROWS[mode]:
            value = args.get(name)
            if value is None:
                continue
            if header in _INDEXED_BUS:
                limit = BUS_DATA_INDEXES[_INDEXED_BUS[header]]
                if isinstance(value, (str, bytes)) or not hasattr(value, "__len__"):
                    raise ValueError(f"{mode} trigger data must be a list of bytes, got {value!r}")
                if len(value) > limit:
                    raise ValueError(f"{mode} trigger takes at most {limit} data bytes, got {len(value)}")
                for i, b in enumerate(value):
                    key = f"{header}#{i}"
                    plan.append((f"data[{i}]", key, *_prepare(mode, f"data[{i}]", FEATURES[key], b)))
                continue
            plan.append((name, header, *_prepare(mode, name, FEATURES[header], value)))
        if mode == "uart" and args.get("baud") is not None and args["baud"] < 1:
            raise ValueError("uart trigger baud must be at least 1")
        self._check_widths(mode, args)
        out: dict = {}
        for name, key, value, send, parse in plan:
            actual = self._apply(FEATURES[key].header, value, parse, f"{mode} trigger {name}", send=send,
                                 key=key if "#" in key else None)
            if name.startswith("data["):
                out.setdefault("data", []).append(actual)
            else:
                out[name] = actual
        out["mode"] = self._set_mode(mode)
        return out

    def _check_widths(self, mode: str, args: dict) -> None:
        """Cross-field rules, checked against the scope's current value of anything not given."""
        if mode in ("uart", "spi") and (args.get("data") is not None or args.get("mask") is not None):
            width = args.get("width")
            if width is None:
                width = _int(self._q(f"{T}:{'UART:WIDTh' if mode == 'uart' else 'SPI:WIDth'}?"))
            for name in ("data", "mask"):
                v = args.get(name)
                if _is_number(v) and v >= 2 ** int(width):
                    raise ValueError(f"{mode} trigger {name} {v:#x} doesn't fit the {int(width)}-bit width")
        if mode == "video" and args.get("line") is not None:
            std = args.get("standard")
            if std is None:
                std = _friendly(FEATURES[f"{T}:TV:STANdard"].tokens)(self._q(f"{T}:TV:STANdard?"))
            last = VIDEO_LINES.get(str(std).lower())
            if last is not None and _is_number(args["line"]) and args["line"] > last:
                raise ValueError(f"video trigger line {args['line']} is past the last {std.upper()} line ({last})")
