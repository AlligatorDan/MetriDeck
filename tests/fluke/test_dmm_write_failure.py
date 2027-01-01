"""A DMM mode change that fails after the backup says where the backup is, and how far the write got."""
from __future__ import annotations

import contextlib

import pytest
from click.testing import CliRunner

from metrideck import cli_fluke
from metrideck.cli import main as cli
from metrideck.errors import ScopeTimeout
from metrideck.instruments.fluke import codec
from metrideck.instruments.fluke.scopemeter import (PHASE_PS_SENT, PHASE_PS_UNCERTAIN, FlukeScopeMeter)
from metrideck.instruments.fluke.writable import SetReadbackError
from .test_what_the_meter_kept import stub_190


def _fails(error):
    def keeps(_sent):
        raise error
    return keeps


DMM_VIEW = {40: b"\x02"}
CALLS = [(["set", "V DC"], {}, lambda meter, folder: meter.set_dmm("V DC", folder)),
         (["read", "--function", "V DC"], {}, lambda meter, folder: meter.set_dmm("V DC", folder)),
         (["exit"], DMM_VIEW, lambda meter, folder: meter.exit_dmm(folder))]


@pytest.mark.parametrize("_args, edits, call", CALLS)
@pytest.mark.parametrize("error", [ScopeTimeout("no answer"), KeyboardInterrupt()])
def test_an_error_from_the_send_carries_the_backup_and_the_phase(tmp_path, _args, edits, call, error):
    meter = FlukeScopeMeter(stub_190(_fails(error), edits=edits))
    with pytest.raises(type(error)) as caught:
        call(meter, tmp_path)
    assert caught.value.backup.is_file() and caught.value.phase == PHASE_PS_UNCERTAIN


@pytest.mark.parametrize("_args, edits, call", CALLS)
def test_a_setup_that_was_not_taken_carries_the_phase(tmp_path, _args, edits, call):
    raw = stub_190(edits=edits).raw
    meter = FlukeScopeMeter(stub_190(lambda _sent: raw, edits=edits))
    with pytest.raises(SetReadbackError) as caught:
        call(meter, tmp_path)
    assert caught.value.backup.is_file() and caught.value.phase == PHASE_PS_SENT


@pytest.mark.parametrize("args, edits, _call", CALLS)
def test_the_command_line_names_the_backup_and_the_phase(tmp_path, monkeypatch, args, edits, _call):
    meter = FlukeScopeMeter(stub_190(_fails(ScopeTimeout("no answer")), edits=edits))
    monkeypatch.setattr(cli_fluke, "_open", lambda ctx: contextlib.nullcontext(meter))
    monkeypatch.setattr(cli_fluke, "_settings_backup_dir", lambda ctx: tmp_path)
    said = CliRunner().invoke(cli, ["fluke", "dmm", *args])
    assert said.exit_code == 2, said.output
    assert f"write phase: {PHASE_PS_UNCERTAIN}" in said.output
    (backup,) = tmp_path.iterdir()
    assert f"backup: {backup}" in said.output and "no answer" in said.output
