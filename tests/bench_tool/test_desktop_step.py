"""The step with the desktop app, which a rehearsal leaves out: here a stand-in for the app, and a person who does with it
what a test wants."""
from __future__ import annotations

import subprocess
import sys

import pytest

from .helpers import bad, run


@pytest.fixture
def with_an_app(tool, bench, monkeypatch):
    """A bench on which `on_at` is what the person makes of the settings before they switch it on in the app."""
    def make(on_at=None, volts=3.3, amps=None, couple_at=None, **says):
        b = bench(volts=volts, amps=amps, says={"Does it show": True, "is CH1 ON": lambda: b.sim.is_on("CH1"),
                        "is CH1 OFF": lambda: not b.sim.is_on("CH1"), **says})
        sim, apps, real = b.person.sim, [], subprocess.Popen

        def popen(args, **kw):
            if "metrideck.desk" not in args:
                return real(args, **kw)
            apps.append(real([sys.executable, "-c", "import time; time.sleep(100)"], **kw))
            return apps[-1]

        def do(text, _sim=None):
            if couple_at and couple_at in text:
                sim.couple(0b1100)
            if "Switch CH1 on there" in text:
                with b.client("desktop") as c:
                    o = c.apply("CH1", **on_at).output if on_at else c.status().output("CH1")
                    c.apply("CH1", on=True, expect_volts=o.v_set, expect_amps=o.i_set)

        def closed():
            with b.client("desktop") as c:
                c.apply("CH1", on=False)
            apps[-1].kill()
            return True
        b.person.says["Close the window"] = closed
        monkeypatch.setattr(tool.subprocess, "Popen", popen)
        fn = tool.STEPS["desktop"].fn

        def desktop(b):
            b.person.sim, b.person.do = None, do
            try:
                fn(b)
            finally:
                b.person.sim = sim
                del b.person.do
        monkeypatch.setitem(tool.STEPS, "desktop", tool.STEPS["desktop"]._replace(fn=desktop))
        return b
    return make


def test_as_it_should_go(tool, with_an_app):
    b = with_an_app()
    code, results = run(tool, b, "desktop")
    assert code == 0, (bad(results["desktop"]), results["desktop"].get("stopped"))
    assert b.sim.on_history("CH1") == [True, False, True, False]


@pytest.mark.parametrize("on_at,volts,amps", [({"volts": 5.0}, 3.3, 0.1), ({"amps": 1.0}, 3.3, 0.1),
                                              ({"volts": 5.04}, 5.0, 0.5), ({"amps": 0.51}, 5.0, 0.5)])
def test_something_else_than_what_was_set_goes_off_at_once(tool, with_an_app, on_at, volts, amps):
    """S6: also what is close to it, and over the limit."""
    b = with_an_app(on_at, volts, amps)
    code, results = run(tool, b, "desktop")
    assert code == 1 and "stopped" in results["desktop"] and not b.sim.is_on("CH1")
    assert not [t for t in b.person.asked if "Close the window" in t]


@pytest.mark.parametrize("when,ons", [("The desktop app opens", 1), ("Switch CH1 on there", 2)])
def test_nor_is_it_left_on_if_the_outputs_are_coupled_by_then(tool, with_an_app, when, ons):
    """S3."""
    b = with_an_app(couple_at=when)
    code, results = run(tool, b, "desktop")
    assert code == 1 and "independent" in results["desktop"]["stopped"] and b.sim.on_history("CH1") == [True, False] * ons


def test_nothing_is_switched_on_there_if_it_shows_something_else(tool, with_an_app):
    b = with_an_app(**{"Does it show": None})
    code, results = run(tool, b, "desktop")
    assert code == 1 and "stopped" in results["desktop"] and b.sim.on_history("CH1") == [True, False]
