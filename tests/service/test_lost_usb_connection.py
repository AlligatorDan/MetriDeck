"""The USB connection to the Hantek is lost (#64): the service drops it, and opens the scope again when it is next used."""
import contextlib

import pytest

from metrideck import hardware as hw
from metrideck.errors import DsoError
from metrideck.scope import Scope
from metrideck.service.client import RemoteTransport

from .conftest import wait_until


@pytest.fixture
def served(make_service, visa_scope):
    service, ep = make_service(visa_scope.open)
    opened = []

    def connect(name="window", kind="gui", **kw):
        opened.append(RemoteTransport.connect(ep, name=name, kind=kind, **{"timeout_ms": 200, "wait_s": 2.0, **kw}))
        return opened[-1]

    yield service, connect
    for t in opened:
        t.close()


def on(visa_scope) -> bool:
    return visa_scope.fake.state["DDS:SWIT"]


def test_a_window_that_stays_connected_gets_the_scope_back(served, visa_scope):
    service, connect = served
    window = connect()
    assert "DSO2D15" in window.query("*IDN?")
    visa_scope.unplug()
    with pytest.raises(DsoError, match="VI_ERROR_CONN_LOST"):
        window.query("*IDN?")
    assert service.status()["usb"] == "error"
    with pytest.raises(DsoError, match="no Hantek"):
        window.query("*IDN?")
    visa_scope.plug_in()
    assert "DSO2D15" in window.query("*IDN?")
    assert service.status()["usb"] == "open" and visa_scope.opened == 2


@pytest.mark.parametrize("kind", ["write", "read"])
def test_the_scope_does_not_stay_locked_by_the_operation_that_failed(served, visa_scope, kind):
    service, connect = served
    window = connect()
    window.query("*IDN?")
    visa_scope.fails.append(kind)
    with pytest.raises(DsoError, match="VI_ERROR_CONN_LOST"):
        window.query("*IDN?")
    wait_until(lambda: service.status()["holder"] is None)
    assert "DSO2D15" in connect("script", "client").query("*IDN?")


def test_another_scope_may_be_plugged_in_instead(served, visa_scope):
    service, connect = served
    window = connect()
    window.query("*IDN?")
    visa_scope.unplug()
    with pytest.raises(DsoError):
        window.query("*IDN?")
    visa_scope.name = "USB0::1183::20574::CN2::0::INSTR"
    visa_scope.plug_in()
    assert "DSO2D15" in connect("script", "client", resource=visa_scope.name).query("*IDN?")
    assert service.status()["resource"] == visa_scope.name


def test_a_reply_that_was_not_read_is_not_the_answer_to_the_next_question(served, visa_scope):
    _service, connect = served
    with contextlib.closing(connect("script", "client")) as t:
        visa_scope.fails.append("read")
        with pytest.raises(DsoError):
            t.query("*IDN?")
        assert float(t.query(":TIM:SCAL?")) == visa_scope.fake.state["TIM:SCAL"]


def test_a_new_connection_on_which_nothing_can_be_read_is_not_the_last(served, visa_scope):
    _service, connect = served
    with contextlib.closing(connect("script", "client")) as t:
        visa_scope.fails += ["read", "read"]        # the second while the reply of the first is thrown away
        for _ in range(2):
            with pytest.raises(DsoError, match="VI_ERROR_CONN_LOST"):
                t.query("*IDN?")
        assert "DSO2D15" in t.query("*IDN?")


@pytest.mark.parametrize("again", [False, True])
def test_the_generator_of_a_program_that_dies_goes_off_over_a_new_connection(served, visa_scope, again):
    """One USB error costs it nothing: neither if the program goes on for a while, nor if it was its last operation."""
    service, connect = served
    t = connect("script", "client")
    Scope(t).gen.enabled = True
    visa_scope.fails.append("write")
    with pytest.raises(DsoError, match="VI_ERROR_CONN_LOST"):
        t.query("*IDN?")
    if again:
        t.query("*IDN?")
    assert on(visa_scope)
    t.abort()
    wait_until(lambda: not on(visa_scope))


def test_the_generator_goes_off_when_the_service_stops_after_a_usb_error(served, visa_scope):
    service, connect = served
    t = connect("script", "client")
    Scope(t).gen.enabled = True
    visa_scope.fails.append("write")
    with pytest.raises(DsoError):
        t.query("*IDN?")
    service.stop()
    assert not on(visa_scope) and service.status()["usb"] == "closed"


def test_a_generator_that_cannot_be_reached_any_more_is_said(served, visa_scope, caplog):
    service, connect = served
    t = connect("script", "client")
    Scope(t).gen.enabled = True
    visa_scope.unplug()
    with pytest.raises(DsoError):
        t.query("*IDN?")
    t.abort()
    wait_until(lambda: "could not switch the generator off, it may still be on" in caplog.text)
    assert on(visa_scope)


def test_a_transfer_that_was_cut_off_is_finished_before_the_next_program(served, visa_scope):
    _service, connect = served
    t = connect("script", "client")
    t.write(":ACQuire:POINts 400000")
    t.write(hw.WAVEFORM_QUERY)
    t.read_raw()
    visa_scope.fails.append("write")
    with pytest.raises(DsoError):
        t.write(hw.WAVEFORM_QUERY)
    t.abort()
    Scope(connect("next", "client")).capture()
    assert visa_scope.fake.jammed is False and visa_scope.fake.depth == 4000
