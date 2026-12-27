"""No test reaches the folders, the service or the instruments of whoever runs it (`_nothing_of_the_owner` in `conftest.py`),
whether it thinks of that or not. Once, a test that did not started the real service, with a board on a port at which the
owner had an instrument."""
from __future__ import annotations

import os
import socket

import pytest

from metrideck.desk import config
from metrideck.drivers import loader
from metrideck.instruments.registry import instruments_path
from metrideck.service.endpoint import service_dir

FOLDERS = {"METRIDECK_SERVICE_DIR": service_dir, "METRIDECK_INSTRUMENTS": instruments_path,
           "METRIDECK_DESK_CONFIG": config.default_config_path, "METRIDECK_PROFILES_DIR": loader.user_profiles_dir}


@pytest.mark.parametrize("unset", [False, True])
def test_every_folder_is_a_private_one(tmp_path_factory, monkeypatch, unset):
    if unset:
        for name in FOLDERS:
            monkeypatch.delenv(name)
    base = tmp_path_factory.getbasetemp().resolve()
    for path in (*(where() for where in FOLDERS.values()), config.documents_dir()):
        assert path.resolve().is_relative_to(base)


def test_a_service_that_is_started_by_accident_is_a_simulated_one():
    assert "--fake" in os.environ["METRIDECK_SERVICE_EXTRA_ARGS"].split()


def test_no_port_no_usb_and_no_network():
    serial, pyvisa = pytest.importorskip("serial"), pytest.importorskip("pyvisa")
    for reach in (lambda: serial.Serial("COM1"), lambda: serial.serial_for_url("/dev/ttyUSB0"), pyvisa.ResourceManager,
                  lambda: socket.create_connection(("192.168.1.50", 5025), timeout=0.1)):
        with pytest.raises(AssertionError, match="a test tried to reach"):
            reach()
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", 1), timeout=0.1)     # (on this PC it may)
