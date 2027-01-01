"""`metrideck -i <LAN scope> measure` and `capture` on the simulated scopes."""
from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from metrideck.cli import main
from metrideck.errors import DsoError
from metrideck.instruments.scpi_scopes import RigolDHO, SiglentHD

SCOPES = [("rigol-dho800", RigolDHO), ("siglent-sds800x-hd", SiglentHD)]


def _open_one(monkeypatch, cls, *, on: bool):
    """The command opens a simulated scope: keep it, with CH2 set, so that its state can be read afterwards."""
    seen = {}
    real = cls.open.__func__

    def opened(klass, *args, **kwargs):
        scope = real(klass, *args, **kwargs)
        scope.set_channel(2, enabled=on)
        seen["scope"] = scope
        scope.close = lambda: None
        return scope

    monkeypatch.setattr(cls, "open", classmethod(opened))
    return seen


@pytest.mark.parametrize("model, cls", SCOPES)
@pytest.mark.parametrize("was_on", [False, True])
def test_enable_leaves_the_channel_as_it_was(monkeypatch, model, cls, was_on):
    seen = _open_one(monkeypatch, cls, on=was_on)
    said = CliRunner().invoke(main, ["--fake", "-i", model, "measure", "ch2", "vpp", "--enable"])
    assert said.exit_code == 0, said.output
    assert "CH2 vpp = " in said.output
    assert seen["scope"].channel_enabled(2) is was_on


@pytest.mark.parametrize("model, cls", SCOPES)
@pytest.mark.parametrize("error, code", [(DsoError("the transfer failed"), 2), (KeyboardInterrupt(), 130)])
def test_enable_is_undone_when_the_measurement_does_not_finish(monkeypatch, model, cls, error, code):
    seen = _open_one(monkeypatch, cls, on=False)

    def fails(self, *args, **kwargs):
        assert self.channel_enabled(2)
        raise error

    monkeypatch.setattr(cls, "capture", fails)
    said = CliRunner().invoke(main, ["--fake", "-i", model, "measure", "ch2", "vpp", "--enable"])
    assert said.exit_code != 0
    assert seen["scope"].channel_enabled(2) is False


@pytest.mark.parametrize("fails_too", [False, True])
def test_a_channel_that_cannot_be_switched_off_again_is_reported(monkeypatch, fails_too):
    _open_one(monkeypatch, RigolDHO, on=False)
    real = RigolDHO.set_channel

    switched_on = []

    def stays_on(self, channel, **kwargs):
        if switched_on and kwargs.get("enabled") is False:
            raise DsoError("the link is gone")
        switched_on.extend([channel] if kwargs.get("enabled") else [])
        real(self, channel, **kwargs)

    monkeypatch.setattr(RigolDHO, "set_channel", stays_on)
    if fails_too:
        def fails(self, *args, **kwargs):
            raise DsoError("the transfer failed")

        monkeypatch.setattr(RigolDHO, "capture", fails)
    said = CliRunner().invoke(main, ["--fake", "-i", "rigol-dho800", "measure", "ch2", "vpp", "--enable"])
    assert said.exit_code == 2
    assert "CH2 of rigol-dho800 was off before and may still be on: the link is gone" in said.output
    assert ("the transfer failed" in said.output) is fails_too
    assert ("CH2 vpp = " in said.output) is not fails_too


@pytest.mark.parametrize("model, cls", SCOPES)
@pytest.mark.parametrize("stopped", [False, True])
def test_capture_says_whether_the_record_is_new(tmp_path, monkeypatch, model, cls, stopped):
    seen = _open_one(monkeypatch, cls, on=True)
    real = cls.capture

    def captured(self, *args, **kwargs):
        if stopped:
            self.stop()
        return real(self, *args, **kwargs)

    monkeypatch.setattr(cls, "capture", captured)
    args = ["--fake", "-i", model, "capture", "--out", str(tmp_path / "rec.npz")]
    said = CliRunner().invoke(main, args)
    assert said.exit_code == 0, said.output
    assert ("warning: not a new record" in said.output) is stopped
    assert seen

    data = json.loads(CliRunner().invoke(main, ["--json", *args]).output)
    assert data["fresh"] is not stopped
    assert data["triggered"] is True


@pytest.mark.parametrize("model, cls", SCOPES)
@pytest.mark.parametrize("state", ["fine", "stopped", "clipped"])
def test_measure_says_when_its_record_is_old_or_clipped(monkeypatch, model, cls, state):
    _open_one(monkeypatch, cls, on=True)
    real = cls.capture

    def captured(self, *args, **kwargs):
        if state == "stopped":
            self.stop()
        cap = real(self, *args, **kwargs)
        cap.traces[1].clipped_input = state == "clipped"
        return cap

    monkeypatch.setattr(cls, "capture", captured)
    said = CliRunner().invoke(main, ["--json", "--fake", "-i", model, "measure", "ch1", "vpp", "freq"])
    assert said.exit_code == 0, said.output
    assert ("not a new record" in said.stderr) is (state == "stopped")
    assert ("CH1 is clipped" in said.stderr) is (state == "clipped")
    values = json.loads(said.stdout)
    assert (values["vpp"] is None) is (state == "clipped") and values["freq"] is not None
