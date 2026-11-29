"""Constants pinned by probing the real DSO2D15. Evidence: docs/hardware-notes.md."""
from __future__ import annotations

VID = 0x049F
PID = 0x505E
RESOURCE_MARKER = "::1183::20574::"  # VID/PID in decimal inside a VISA resource string

COUNTS_PER_DIV = 25
ADC_MAX, ADC_MIN = 127, -128   # probed: an overdriven input pins samples here
BLOCK = 2000              # samples per interleave block when several channels are on
POINTS_PER_CHANNEL = 4000      # the default depth
DEPTHS = (4_000, 40_000, 400_000, 4_000_000, 8_000_000)   # legal :ACQuire:POINts values; 8M is one-channel only
SRATE_CAP_1CH = 250e6           # deep-memory (>= 400k) cap (section 8 of docs/hardware-notes.md)
SRATE_CAP_2CH = 125e6
SRATE_CAP_SHALLOW_1CH = 1e9     # 4k / 40k cap, probed on DSO2D15 at 100 ns and 10 ns/div
SRATE_CAP_SHALLOW_2CH = 500e6
DEEP_SRATE_THRESHOLD = 400_000
PACKET_PAYLOAD = 4000     # waveform bytes per packet at every depth
DIVS = 16                 # horizontal divisions covered by one capture
CHANNELS = (1, 2)

WAVEFORM_QUERY = "PRIVate:WAVeform:DATA:ALL?"
HEADER_LEN = 128
EMPTY_PACKET_LEN_FIELD = b"000000000"   # '#9000000000' = no data available yet

# friendly name -> SCPI token. Only items that return real values on this firmware.
MEASURE_ITEMS: dict[str, str] = {
    "vmax": "VMAX", "vmin": "VMIN", "vpp": "VPP", "vtop": "VTOP", "vbase": "VBASe",
    "vamp": "VAMP", "vavg": "VAVG", "vmid": "VMID", "overshoot": "OVERshoot",
    "preshoot": "PREShoot", "period": "PERiod", "freq": "FREQuency", "rise": "RTIMe",
    "fall": "FTIMe", "duty": "PDUTy", "nduty": "NDUTy",
    "pwidth": "PPULses", "nwidth": "NPULses",   # firmware has PWIDth/PPULses swapped
}
# Time-based items: a reading of exactly 0 means "could not measure" (no signal).
TIME_ITEMS = frozenset({"period", "freq", "rise", "fall", "duty", "nduty", "pwidth", "nwidth"})
MEASURE_UNITS = {"period": "s", "freq": "Hz", "rise": "s", "fall": "s", "duty": "%", "nduty": "%",
                 "pwidth": "s", "nwidth": "s", "overshoot": "%", "preshoot": "%"}  # others: V
# Unsupported on this firmware (return the 1.000e+03 placeholder or garbage).
UNSUPPORTED_ITEMS = frozenset({"vrms", "area", "parea", "rdelay", "fdelay", "rphase", "fphase",
                               "tvmax", "tvmin", "pslew", "nslew", "vupper", "vlower", "variance",
                               "pvrms", "pedges", "nedges"})

DDS_SHAPES: dict[str, str] = {
    "sine": "SINE", "square": "SQUAre", "ramp": "RAMP", "exp": "EXP", "noise": "NOISe",
    "dc": "DC", "arb1": "ARB1", "arb2": "ARB2", "arb3": "ARB3", "arb4": "ARB4",
}

COUPLINGS = ("DC", "AC", "GND")
PROBES = (1.0, 10.0, 100.0, 1000.0)
SLOPES = {"rise": "RISIng", "fall": "FALLing", "either": "EITHer"}
SWEEPS = {"auto": "AUTO", "normal": "NORMal", "single": "SINGle"}


def srate_cap(points: float, channels: int = 1) -> float:
    """Maximum sample rate of the DSO2D15 at `points` per channel and `channels` enabled channels.

    Probed on firmware 3.0.0: 4k/40k cap at 1 GSa/s (1 ch) or 500 MSa/s (2 ch); deep memory
    (400k, 4M, 8M) caps at 250 MSa/s (1 ch) or 125 MSa/s (2 ch).
    """
    if points >= DEEP_SRATE_THRESHOLD:
        return SRATE_CAP_1CH if channels < 2 else SRATE_CAP_2CH
    return SRATE_CAP_SHALLOW_1CH if channels < 2 else SRATE_CAP_SHALLOW_2CH


def capped_srate(points: float, timebase: float, channels: int = 1) -> float:
    """Sample rate of a capture: points / (16 x timebase), capped (docs/hardware-notes.md section 8).

    The unit runs at most 1 GSa/s (1 ch) / 500 MSa/s (2 ch) at 4k/40k, and 250 MSa/s (1 ch) /
    125 MSa/s (2 ch) at 400k/4M/8M; above the cap the captured window grows past 16 divisions.
    """
    if timebase <= 0:
        raise ValueError(f"timebase must be positive, got {timebase!r}")
    return min(points / (DIVS * timebase), srate_cap(points, channels))


def one_two_five(lo: float, hi: float) -> tuple[float, ...]:
    out = []
    decade = 1e-12
    while decade <= hi * 10:
        for m in (1, 2, 5):
            v = round(m * decade, 15)
            if lo * 0.999 <= v <= hi * 1.001:
                out.append(v)
        decade *= 10
    return tuple(out)


# V/div at probe 1x (multiply by probe ratio). Manual: 500 uV .. 10 V; low end unverified.
CH_SCALES_1X = one_two_five(1e-3, 10.0)
TIMEBASES = one_two_five(2e-9, 100.0)

RANGES: dict[str, tuple[float, float]] = {
    "ch_offset": (-50.0, 50.0),       # clamps; true range depends on scale
    "trigger_level": (-50.0, 50.0),
    "dds_freq": (0.1, 25e6),
    "dds_amp": (0.01, 7.0),
    "dds_offset": (-2.5, 2.5),
    "dds_duty": (0.0, 100.0),
}
