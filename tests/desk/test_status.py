"""Status model: service status dict -> what the status bar shows and what is allowed."""
import calendar
import time

from hantek_dso2000.desk.status import StatusView, view

ME = 999
SINCE = calendar.timegm((2026, 11, 18, 14, 32, 5, 0, 0, 0))     # 14:32 UTC


def _status(holder=None, clients=(), usb="open"):
    return {"usb": usb, "resource": "USB0::fake", "holder": holder, "waiting": [], "clients": list(clients)}


def _client(name, pid, kind="client", share=False, cid=1):
    return {"id": cid, "name": name, "pid": pid, "kind": kind, "share": share}


def test_status_texts(monkeypatch):
    monkeypatch.setattr(time, "localtime", time.gmtime)        # "since" shown in local time: pin it to UTC

    free = view(_status(), ME)
    assert free == StatusView("green", "Scope free", None, True, None, None)

    holder = {**_client("pytest", 4120), "since": SINCE, "activity": "capture 37 %"}
    held = view(_status(holder, [_client("pytest", 4120)]), ME)
    assert held.color == "amber"
    assert held.text == "In use by pytest (PID 4120) since 14:32 · capture 37 %"
    assert held.holder == holder
    assert held.can_use_scope is False
    assert held.reason == "waiting for pytest"

    quiet = view(_status({**holder, "activity": None}), ME)
    assert quiet.text == "In use by pytest (PID 4120) since 14:32"

    usb_error = view(_status(usb="error"), ME)
    assert (usb_error.color, usb_error.text) == ("red", "Scope not connected")
    assert usb_error.can_use_scope is False and usb_error.reason == "scope not connected"

    down = view(None, ME)
    assert (down.color, down.text) == ("red", "Scope service not running")
    assert down.can_use_scope is False and down.reason == "scope service not running"

    shared = view(_status(clients=[_client("Scope Desk", ME, "gui", cid=1),
                                   _client("notebook", 77, share=True, cid=2)]), ME)
    assert shared.settings_locked_by == "notebook (PID 77)"
    assert shared.can_use_scope is True and shared.color == "green"


def test_gui_holders_do_not_block_scope_use(monkeypatch):
    monkeypatch.setattr(time, "localtime", time.gmtime)
    me = {**_client("Scope Desk", ME, "gui"), "since": SINCE, "activity": None}
    mine = view(_status(me), ME)
    assert mine.color == "amber" and mine.can_use_scope is True and mine.reason is None
    other_gui = {**_client("Scope Desk", 5, "gui"), "since": SINCE, "activity": None}
    assert view(_status(other_gui), ME).can_use_scope is True
    # same PID but not a gui (e.g. a script in the same process) is not "me"
    script = {**_client("helper", ME, "client"), "since": SINCE, "activity": None}
    assert view(_status(script), ME).can_use_scope is False


def test_own_share_client_does_not_lock_settings():
    st = _status(clients=[_client("Scope Desk", ME, "gui", share=True)])
    assert view(st, ME).settings_locked_by is None
