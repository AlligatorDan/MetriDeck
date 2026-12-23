"""`tools/bench_outputs.py`, the guided bench test, on a simulated instrument and with a person who answers what a test
wants. The rules (thirteenth and fourteenth review):

* Only a clear yes is a person's word that an output is off. Without it nothing is confirmed, and nothing goes on again.
* Nothing is switched on before all of it is seen to be off, independent and without a timer, whichever steps are chosen,
  and nothing at more than the limits.
* What is to be seen and does not agree with what is reported ends the test.
* Whatever happens, everything is switched off first; then it is shown, asked and saved.
* How it ended is a result too: what the last Safe State did, and what the person said then.
* Only looking sends nothing but questions, also when something goes wrong.

(More files than one, because each test runs real services, and CI gives a file to one worker.)"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[2] / "tools" / "bench_outputs.py"
SPD = "siglent-spd3303x"


@pytest.fixture
def tool(monkeypatch):
    spec = importlib.util.spec_from_file_location("bench_outputs", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ("METRIDECK_SERVICE_DIR", "METRIDECK_INSTRUMENTS", "METRIDECK_DESK_CONFIG"):
        monkeypatch.setenv(name, "")            # the tool sets them: put back afterwards
    return module


@pytest.fixture
def words(monkeypatch) -> list[str]:
    """What the tool told MetriDeck in a person's name: which outputs are off, and "rearm"."""
    from metrideck.outputs.client import OutputClient

    said, off, rearm = [], OutputClient.acknowledge_off, OutputClient.rearm
    monkeypatch.setattr(OutputClient, "acknowledge_off", lambda c, ch, **kw: (said.append(ch), off(c, ch, **kw))[1])
    monkeypatch.setattr(OutputClient, "rearm", lambda c, *a, **kw: (said.append("rearm"), rearm(c, *a, **kw))[1])
    return said


@pytest.fixture
def bench(tool, tmp_path):
    """A bench with a simulated instrument, and a person who answers as it is unless a test says otherwise: `says`, a
    part of a question -> the answer (or an exception, or something to call for it)."""
    made = []

    def make(model: str = SPD, *, says=None, volts: float = 3.3, amps: float | None = None):
        class Says(tool.Person):
            def ask(self, text, sim=None):
                for part, answer in self.says.items():
                    if part in text:
                        self.asked.append(text)
                        if isinstance(answer, BaseException):
                            raise answer
                        return answer() if callable(answer) else answer
                return super().ask(text, sim)

        sim = tool.SimServer(model)
        person = Says(sim)
        person.says, person.asked = dict(says or {}), []
        b = tool.Bench(tmp_path / f"run{len(made)}", model, sim.address, person, amps, volts)
        b.sim = sim.sim
        made.append((sim, b))
        return b
    yield make
    for sim, b in made:
        sim.plug(False)
        if b.host is not None and b.host.poll() is None:
            b.kill_service()
