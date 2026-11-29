import numpy as np
import pytest

from freescope.errors import ProtocolError
from freescope.fluke123 import _SerialSession, decode_waveform
from freescope.waveform import Capture


def fluke_reply(*counts, fmt=0x82):
    def block(header, body):
        return b"#0" + bytes([header]) + len(body).to_bytes(2, "big") + body + bytes([sum(body) % 256])

    def decimal(mantissa, exponent):
        return mantissa.to_bytes(2, "big", signed=True) + exponent.to_bytes(1, "big", signed=True)

    admin = (
        bytes([1, 1, 128, 1, 7])
        + decimal(2, -1) + decimal(-4, -6) + decimal(5, -4) + decimal(2, -6)
        + b"19950101001424"
    )
    flags = (14070, -14087, -32767)
    words = b"".join(n.to_bytes(2, "big", signed=True) for n in counts)
    samples = (bytes([fmt]) + b"".join(n.to_bytes(2, "big", signed=True) for n in flags)
               + len(counts).to_bytes(2, "big") + words)
    return block(128, admin) + b"," + block(129, samples) + b"\r"


def test_fluke_scaling_trigger_and_resolution_survive_save(tmp_path):
    capture, settings = decode_waveform(fluke_reply(-1000, 0, 1000, 2000), triggered=True)
    path = tmp_path / "fluke.npz"
    capture.save(path)
    restored = Capture.load(path)
    assert restored.fresh is None and restored.triggered
    assert restored.ch1.srate == pytest.approx(500_000)
    assert restored.ch1.count == pytest.approx(0.0005)
    assert not restored.ch1.clipped
    assert restored.ch1.window(0, 1e-6, 1e-6).count == restored.ch1.count
    np.testing.assert_allclose(restored.ch1.volts, [-0.3, 0.2, 0.7, 1.2])
    np.testing.assert_allclose(restored.ch1.time_from_trigger, [-4e-6, -2e-6, 0, 2e-6])
    assert settings[":CHANnel1:COUPling"] == "DC"


def test_fluke_rejects_bad_checksum_and_incomplete_replies():
    raw = fluke_reply(-1, 1)
    damaged = raw[:-2] + bytes([raw[-2] ^ 1]) + raw[-1:]
    with pytest.raises(ProtocolError, match="checksum"):
        decode_waveform(damaged)
    with pytest.raises(ProtocolError, match="truncated"):
        decode_waveform(raw[:-3])


@pytest.mark.parametrize("counts,fmt,error", [
    ((-1, 1), 0xc2, "sample format"),
    ((-32767, 1), 0x82, "overloaded or invalid"),
])
def test_fluke_rejects_unsupported_samples(counts, fmt, error):
    with pytest.raises(ProtocolError, match=error):
        decode_waveform(fluke_reply(*counts, fmt=fmt))


def test_fluke_retries_an_explicitly_rejected_waveform_query(monkeypatch):
    class Port:
        baudrate = 19200
        replies = iter((b"1\r", b"0\r"))
        writes = []

        def read(self, size):
            return next(self.replies)

        def reset_input_buffer(self):
            pass

        def write(self, data):
            self.writes.append(data)

    monkeypatch.setattr("freescope.fluke123.time.sleep", lambda _: None)
    port = Port()
    _SerialSession(port).command("QW 11", retry_rejected=True)
    assert port.writes == [b"QW 11\r", b"QW 11\r"]
