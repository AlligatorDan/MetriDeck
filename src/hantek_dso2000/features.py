"""Declarative table of the scope settings added after round 1 (triggers, acquisition, channel extras,
generator modulation and burst).

One row per SCPI setting: its kind, legal values and the reply the real unit gave by default
(tools/probe5_results.json). The library validates against it, the fake scope simulates it, and the
restore journal walks it - in table order, which is the restore order.

Evidence for the values: docs/hardware-notes.md sections 10 and 11.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Kind = Literal["enum", "float", "int", "bool01", "boolonoff", "text"]


@dataclass(frozen=True)
class Setting:
    header: str
    kind: Kind
    tokens: dict[str, str] | None = None     # enum: friendly -> SCPI token
    lo: float | None = None
    hi: float | None = None
    clamp: bool = False                      # the scope clamps out-of-range values instead of ignoring them
    index: int | None = None                 # indexed bus data: written "HEADER i,v", queried "HEADER? i"
    default: str = ""                        # the real unit's reply before anything was changed
    legal: tuple[float, ...] | None = None   # numeric values must be one of these

    @property
    def key(self) -> str:
        return self.header if self.index is None else f"{self.header}#{self.index}"

    @property
    def query_cmd(self) -> str:
        return self.header + "?" if self.index is None else f"{self.header}? {self.index}"

    def write_cmd(self, value: str) -> str:
        return f"{self.header} {value}" if self.index is None else f"{self.header} {self.index},{value}"


# ---- friendly -> SCPI token maps ------------------------------------------------------------
SOURCES = {"1": "CHANnel1", "2": "CHANnel2"}
WHEN = {"equal": "EQUAl", "not_equal": "NEQUal", "greater": "GREAt", "less": "LESS"}
POLARITY = {"positive": "POSItive", "negative": "NEGAtive"}
EDGES = {"rising": "RISIng", "falling": "FALLing"}
TRIGGER_MODES = {"edge": "EDGE", "pulse": "PULSe", "video": "TV", "slope": "SLOPe", "timeout": "TIMeout",
                 "pattern": "PATTern", "interval": "INTerval", "runt": "UNDerthrow", "uart": "UART",
                 "lin": "LIN", "can": "CAN", "spi": "SPI", "i2c": "IIC"}
VIDEO_STANDARDS = {"ntsc": "NTSC", "pal": "PAL"}
VIDEO_SYNC = {"all_lines": "ALINes", "line": "LINEs", "field1": "FIEld1", "field2": "FIEld2",
              "all_fields": "AFIelds"}
VIDEO_LINES = {"ntsc": 525, "pal": 625}
PATTERN_LEVELS = {"high": "H", "low": "L", "any": "X"}
UART_CONDITIONS = {"start": "START", "stop": "STOP", "data": "READ_DATA", "parity_error": "PARITY_ERR",
                   "error": "COM_ERR"}
PARITIES = {"none": "NONE", "odd": "ODD", "even": "EVEN"}
IDLE = {"low": "LOW", "high": "HIGH"}
CAN_CONDITIONS = {"start": "FRAM_STARE", "remote_id": "FRAM_REMO_ID", "data_id": "FRAM_DATA_ID",
                  "error": "ERR_ALL", "ack_error": "ACK_ERR"}
LIN_CONDITIONS = {"break": "INTERVAL_FIELD", "sync": "SYNC_FIELD", "id_field": "ID_FIELD", "data": "DATA",
                  "id": "IDENTIFIER", "id_data": "ID_DATA"}
I2C_CONDITIONS = {"start": "START", "stop": "STOP", "ack_lost": "ACK_LOST", "address_nack": "ADDR_NO_ACK",
                  "restart": "RESTART", "data": "READ_DATA"}
SPI_EDGES = {"rising": "Rising", "falling": "Falling"}
ACQ_TYPES = {"normal": "NORMal", "average": "AVERage", "peak": "PEAK"}
ACQ_COUNTS = (4, 8, 16, 32, 64, 128, 256)
MOD_KINDS = {"am": "AM", "fm": "FM"}
MOD_WAVES = {"sine": "SINE", "square": "SQUAre", "ramp": "RAMP"}
BURST_TYPES = {"cycles": "N_CYCLE", "infinite": "INFInit"}

# ---- limits (probe 7) ------------------------------------------------------------------------
TIME_RANGE = (8e-9, 10.0)        # manual; the unit also took 7 ns and 11 s
LEVEL_RANGE = (-50.0, 50.0)
HOLDOFF_RANGE = (1e-9, 10.0)
MOD_FREQ_RANGE = (1.0, 50e3)     # 100 kHz was ignored
AM_DEPTH_RANGE = (0.0, 120.0)    # clamps
FM_DEV_RANGE = (0.0, 25e6)       # clamped to 2000 Hz in probe 7 (carrier-dependent): read back
BURST_RANGE = (1, 1024)          # clamps
BAUD_RANGE = (1, 10_000_000)
CAN_BAUD_RANGE = (10_000, 1_000_000)
CAN_ID_MAX = 0x1FFFFFFF
IIC_ADDR_MAX = 127
LIN_ID_MAX = 63
SPI_MAX = 2 ** 32 - 1
BUS_DATA_INDEXES = {"CAN": 4, "LIN": 4, "IIC": 8}


def _rows() -> list[Setting]:
    S = Setting
    T = ":TRIGger"
    src = dict(kind="enum", tokens=SOURCES, default="CHANnel1")
    lvl = dict(kind="float", lo=LEVEL_RANGE[0], hi=LEVEL_RANGE[1])
    tm = dict(kind="float", lo=TIME_RANGE[0], hi=TIME_RANGE[1], default="2.000000e-07")
    pol = dict(kind="enum", tokens=POLARITY, default="POSItive")
    when = dict(kind="enum", tokens=WHEN, default="GREAt")
    idle = dict(kind="enum", tokens=IDLE, default="HIGH")
    rows: list[Setting] = []
    # 1. channel extras and acquisition (count before type)
    for n in (1, 2):
        rows += [S(f":CHANnel{n}:BWLimit", "bool01", default="0"), S(f":CHANnel{n}:INVert", "bool01", default="0")]
    rows += [S(":ACQuire:COUNt", "int", lo=4, hi=256, legal=ACQ_COUNTS, default="8"),
             S(":ACQuire:TYPE", "enum", ACQ_TYPES, default="NORMal")]
    # 2. trigger sub-settings, every mode
    rows += [S(f"{T}:PULSe:SOURce", **src), S(f"{T}:PULSe:POLarity", **pol), S(f"{T}:PULSe:WHEN", **when),
             S(f"{T}:PULSe:WIDth", **tm), S(f"{T}:PULSe:LEVel", **lvl, default="0.000000e+00")]
    rows += [S(f"{T}:SLOPe:SOURce", **src), S(f"{T}:SLOPe:POLarity", **pol), S(f"{T}:SLOPe:WHEN", **when),
             S(f"{T}:SLOPe:WIDth", **tm), S(f"{T}:SLOPe:ALEVel", **lvl, default="2.000000e+01"),
             S(f"{T}:SLOPe:BLEVel", **lvl, default="-2.000000e+01")]
    rows += [S(f"{T}:TV:SOURce", **src), S(f"{T}:TV:POLarity", **pol),
             S(f"{T}:TV:MODE", "enum", VIDEO_SYNC, default="ALINes"),
             S(f"{T}:TV:STANdard", "enum", VIDEO_STANDARDS, default="NTSC"),
             S(f"{T}:TV:LINE", "int", lo=1, hi=625, default="1"),
             S(f"{T}:VIDeo:LEVel", **lvl, default="0.000000e+00")]
    rows += [S(f"{T}:TIMeout:SOURce", **src), S(f"{T}:TIMeout:POLarity", **pol), S(f"{T}:TIMeout:WIDth", **tm),
             S(f"{T}:TIMeout:LEVel", **lvl, default="0.000000e+00")]
    rows += [S(f"{T}:INTERVAl:SOURce", **src), S(f"{T}:INTERVAl:SLOp", "enum", EDGES, default="RISIng"),
             S(f"{T}:INTERVAl:WHEN", **when), S(f"{T}:INTERVAl:TIME", **tm),
             S(f"{T}:INTERVAl:ALEVel", **lvl, default="-2.000000e+01")]
    rows += [S(f"{T}:UNDER_Am:SOURce", **src), S(f"{T}:UNDER_Am:POLarity", **pol), S(f"{T}:UNDER_Am:WHEN", **when),
             S(f"{T}:UNDER_Am:TIME", **tm), S(f"{T}:UNDER_Am:ALEVel", **lvl, default="2.000000e+01"),
             S(f"{T}:UNDER_Am:BLEVel", **lvl, default="-2.000000e+01")]
    rows += [S(f"{T}:PATTern:PATTern", "text", default="H,H")]
    rows += [S(f"{T}:UART:SOURce", **src), S(f"{T}:UART:CONdition", "enum", UART_CONDITIONS, default="START"),
             S(f"{T}:UART:BAUd", "int", lo=0, hi=BAUD_RANGE[1], default="0"),   # unit starts at 0; uart() needs >= 1
             S(f"{T}:UART:WIDTh", "int", lo=5, hi=8, clamp=True, default="8"),
             S(f"{T}:UART:DATA", "int", lo=0, hi=255, clamp=True, default="255"),
             S(f"{T}:UART:PARIty", "enum", PARITIES, default="NONE"),
             S(f"{T}:UART:ALEVel", **lvl, default="0.000000e+00")]
    rows += [S(f"{T}:LIN:SOURce", **src), S(f"{T}:LIN:IDLe", **idle),
             S(f"{T}:LIN:BAUd", "int", lo=BAUD_RANGE[0], hi=BAUD_RANGE[1], default="115200"),
             S(f"{T}:LIN:CONdition", "enum", LIN_CONDITIONS, default="IDENTIFIER"),
             S(f"{T}:LIN:ID", "int", lo=0, hi=LIN_ID_MAX, clamp=True, default="63")]
    rows += [S(f"{T}:LIN:DATA", "int", lo=0, hi=255, index=i, default="255") for i in range(BUS_DATA_INDEXES["LIN"])]
    rows += [S(f"{T}:CAN:SOURce", **src), S(f"{T}:CAN:IDLe", **idle),
             S(f"{T}:CAN:BAUd", "int", lo=CAN_BAUD_RANGE[0], hi=CAN_BAUD_RANGE[1], default="125000"),
             S(f"{T}:CAN:CONdition", "enum", CAN_CONDITIONS, default="FRAM_STARE"),
             S(f"{T}:CAN:ID", "int", lo=0, hi=CAN_ID_MAX, clamp=True, default="65535"),
             S(f"{T}:CAN:DLC", "int", lo=1, hi=8, default="8")]
    rows += [S(f"{T}:CAN:DATA", "int", lo=0, hi=255, index=i, default="255") for i in range(BUS_DATA_INDEXES["CAN"])]
    rows += [S(f"{T}:CAN:ALEVel", **lvl, default="0.000000e+00")]
    rows += [S(f"{T}:IIC:SCL:SOURce", **src), S(f"{T}:IIC:SDA:SOURce", **{**src, "default": "CHANnel2"}),
             S(f"{T}:IIC:CONdition", "enum", I2C_CONDITIONS, default="START"),
             S(f"{T}:IIC:ADDer", "int", lo=0, hi=IIC_ADDR_MAX, clamp=True, default="63")]
    rows += [S(f"{T}:IIC:DATA", "int", lo=0, hi=255, index=i, default="255") for i in range(BUS_DATA_INDEXES["IIC"])]
    rows += [S(f"{T}:IIC:ALEVel", **lvl, default="2.000000e+01"), S(f"{T}:IIC:BLEVel", **lvl, default="0.000000e+00")]
    rows += [S(f"{T}:SPI:SCL:SOURce", **src), S(f"{T}:SPI:SDA:SOURce", **{**src, "default": "CHANnel2"}),
             S(f"{T}:SPI:SCK", "enum", SPI_EDGES, default="Rising"),
             S(f"{T}:SPI:WIDth", "int", lo=4, hi=32, clamp=True, default="8"),
             S(f"{T}:SPI:DATA", "int", lo=0, hi=SPI_MAX, default="255"),
             S(f"{T}:SPI:MASK", "int", lo=0, hi=SPI_MAX, default="0"),
             S(f"{T}:SPI:ALEVel", **lvl, default="2.000000e+01"), S(f"{T}:SPI:BLEVel", **lvl, default="0.000000e+00")]
    # 3. trigger mode last among the trigger settings, then holdoff
    rows += [S(f"{T}:MODE", "enum", TRIGGER_MODES, default="EDGE"),
             S(f"{T}:HOLDoff", "float", lo=HOLDOFF_RANGE[0], hi=HOLDOFF_RANGE[1], default="0.000000020000")]
    # 4. generator: depth/deviation shares one header, so it goes back before the type
    rows += [S(":DDS:MODE:WAVE:TYPE", "enum", MOD_WAVES, default="SINE"),
             S(":DDS:MODE:FREQ", "float", lo=MOD_FREQ_RANGE[0], hi=MOD_FREQ_RANGE[1], default="4.450000e+04"),
             S(":DDS:MODE:DEPThordeviation", "float", lo=0.0, hi=FM_DEV_RANGE[1], default="100"),
             S(":DDS:MODE:TYPE", "enum", MOD_KINDS, default="AM"),
             S(":DDS:WAVE:MODE", "boolonoff", default="OFF"),
             S(":DDS:BURSt:CNT", "int", lo=BURST_RANGE[0], hi=BURST_RANGE[1], clamp=True, default="3"),
             S(":DDS:BURSt:TYPE", "enum", BURST_TYPES, default="N_CYCLE"),
             S(":DDS:BURSt:SWITch", "boolonoff", default="OFF")]
    return rows


FEATURES: dict[str, Setting] = {s.key: s for s in _rows()}

# Trigger levels are stored per source channel on the unit (probed for UART; edge works the same way):
# changing a source changes what the level reads. level header -> its source header.
LEVEL_SOURCE: dict[str, str] = {
    ":TRIGger:PULSe:LEVel": ":TRIGger:PULSe:SOURce",
    ":TRIGger:SLOPe:ALEVel": ":TRIGger:SLOPe:SOURce", ":TRIGger:SLOPe:BLEVel": ":TRIGger:SLOPe:SOURce",
    ":TRIGger:VIDeo:LEVel": ":TRIGger:TV:SOURce",
    ":TRIGger:TIMeout:LEVel": ":TRIGger:TIMeout:SOURce",
    ":TRIGger:INTERVAl:ALEVel": ":TRIGger:INTERVAl:SOURce",
    ":TRIGger:UNDER_Am:ALEVel": ":TRIGger:UNDER_Am:SOURce", ":TRIGger:UNDER_Am:BLEVel": ":TRIGger:UNDER_Am:SOURce",
    ":TRIGger:UART:ALEVel": ":TRIGger:UART:SOURce",
    ":TRIGger:CAN:ALEVel": ":TRIGger:CAN:SOURce",
    ":TRIGger:IIC:ALEVel": ":TRIGger:IIC:SCL:SOURce", ":TRIGger:IIC:BLEVel": ":TRIGger:IIC:SDA:SOURce",
    ":TRIGger:SPI:ALEVel": ":TRIGger:SPI:SCL:SOURce", ":TRIGger:SPI:BLEVel": ":TRIGger:SPI:SDA:SOURce",
}
