"""Which instrument plays which role, and what it can do there. Nothing is opened or asked for this."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from .. import hardware as hw
from ..auxio.profile import IoProfile
from ..drivers.loader import REGISTRY, DriverRegistration
from ..instruments.fluke.profiles import PROFILES as FLUKES
from ..instruments.models import ModelDescription, get_model
from ..instruments.registry import InstrumentConfig, entries_of_unknown_models, find_instrument, load_instruments
from ..outputs.profile import ProtectedProfile, compiled
from .fields import PlanError, Problem, Word, Wrong, a_name, a_table, a_word, nearest, needed, only, read_tree
from .plan import Role, read_text

BENCH_VERSION = 1
_KIND_NAMES = {"supply": "a power supply", "load": "a load", "generator": "a generator", "scope": "a scope",
               "meter": "a meter", "lcr": "an LCR meter", "io": "an I/O board"}
# With --fake and nothing bound: the first of these that has what the role asks for.
_SIMULATED = {"supply": ("kiprim-dc310s", "siglent-spd3303x"), "load": ("owon-oel3015",), "generator": ("dso2d15",),
              "scope": ("dso2d15",), "meter": ("owon-xdm1041",), "lcr": ("openlcr",), "io": ()}


@dataclass(frozen=True)
class BoundReading:
    role: str
    name: str                                       # as the instrument's log has it: CH1.voltage, t_board
    unit: str | None = None                         # None: not known before it is read
    words: tuple[str, ...] | None = None            # a named value: these are its names
    never_said: bool = False                        # the instrument gives a number and never its unit
    instead: tuple[str, ...] = ()                   # then: other readings of it whose unit is known


@dataclass(frozen=True)
class BoundRole:
    role: Role
    instrument: str                                 # its id; for one that is only simulated, its model
    model: ModelDescription
    config: InstrumentConfig | None = None          # None: only simulated
    channel: str | None = None                      # of a supply
    limits: ProtectedProfile | None = None          # of a supply or load
    board: IoProfile | None = None
    own: bool = False                               # nobody has said which one: it gets a simulator of its own

    @property
    def unit(self) -> str:
        """Two roles with the same are the same instrument."""
        return f"simulated for {self.role.name}" if self.own else self.instrument

    @property
    def is_fluke(self) -> bool:
        return self.model.id in FLUKES

    @property
    def tested(self) -> bool | None:
        """Has this model been tried with MetriDeck? None: a board of somebody's own, which is no model."""
        return None if self.board is not None else self.model.tested_firmware is not None

    @property
    def switches(self) -> tuple[str, ...]:
        """What only one role can have: the outputs that this one switches."""
        if self.board is not None:
            return tuple(name for name in self.role.uses if name in self.board.outputs)
        return {"supply": (self.channel or "",), "load": ("input",), "generator": ("generator",)}.get(self.role.kind, ())

    def reading(self, name: str, at: Word) -> BoundReading:
        me = f"{self.role.name} ({self.model.display_name})"
        if self.board is not None:
            if name not in self.role.uses:
                raise Wrong(at, f"{at}: {name!r} is not in the uses of {self.role.name}{nearest(name, self.role.uses)}")
            if name in self.board.actions:
                raise Wrong(at, f"{at}: {name} is an action of {me}, not a reading")
            channel = self.board.channel(name)
            return BoundReading(self.role.name, name, channel.unit,
                                None if channel.values is None else tuple(channel.values))
        known = () if self.role.kind == "generator" else tuple(
            r for r in self.model.readings if (self.channel is None or r.startswith(f"{self.channel}."))
            and ("." in r or not self.model.has_multimeter))        # (plans use a handheld as a scope only)
        known += tuple(name for name in self._functions() if name not in known)
        if name not in known:
            raise Wrong(at, f"{at}: {me} has no reading {name!r}{nearest(name, known)}")
        unit = self._unit(name)
        return BoundReading(self.role.name, name, unit, never_said=unit is None and self._never_says_units(),
                            instead=self._functions())

    def _functions(self) -> tuple[str, ...]:
        """Of a multimeter with a YAML profile: `vdc`, `res`, ... select the function that they read, and have a unit."""
        registration = REGISTRY.get(self.model.id)
        if self.role.kind != "meter" or registration is None or registration.profile is None:
            return ()
        return tuple(key.removeprefix("read_") for key, command in registration.profile.commands.items()
                     if key.startswith("read_") and command.query and command.unit)

    def _never_says_units(self) -> bool:
        if self.is_fluke:
            fluke = FLUKES[self.model.id]                   # one that names its readings by input gives only the number
            return all(name.partition(".")[0] in fluke.inputs for name in fluke.reading_fields)
        registration = REGISTRY.get(self.model.id)
        return self.role.kind == "meter" and registration is not None and registration.profile is not None

    def _unit(self, name: str) -> str | None:
        registration = REGISTRY.get(self.model.id)
        if registration is not None and registration.profile is not None:
            return registration.profile.reading_unit(name)
        if self.role.kind == "lcr":
            return {"z": "Ω", "theta": "°"}.get(name)
        if self.is_fluke:
            return FLUKES[self.model.id].reading_units.get(name)    # None: whatever its display shows
        return hw.MEASURE_UNITS.get(name.rpartition(".")[2], "V" if self.role.kind == "scope" and "." in name else None)


# ---- what the user says ----------------------------------------------------------------------------------------
def load_bench(path: str | Path) -> dict[str, str]:
    """A bench file: `metrideck_bench: 1` and `bind: {rail: kiprim}`. It can name more roles than a plan has."""
    text = read_text(path)
    try:
        top = a_table(read_tree(text), "a bench file")
        version = a_word(needed(top, "metrideck_bench", "a bench file"), "metrideck_bench")
        if version != str(BENCH_VERSION):
            raise Wrong(version, f"this MetriDeck reads bench files of version {BENCH_VERSION}, not {version!r}")
        only(top, ("metrideck_bench", "bind"), "a bench file")
        return {str(a_name(role, "bind")): str(a_word(name, f"bind: {role}").strip())
                for role, name in a_table(needed(top, "bind", "a bench file"), "bind").items()}
    except Wrong as exc:
        raise PlanError(str(path), [exc.problem]) from None


# ---- roles to instruments --------------------------------------------------------------------------------------
def bind_roles(roles: Mapping[str, Role], binding: Mapping[str, str] | None = None, *,
               fake: bool = False) -> tuple[dict[str, BoundRole], list[Problem]]:
    """`binding`: role to instrument id; a role that is not in it is the instrument of its own name. With `fake`, a model
    can be named, too, and a role with no instrument gets a simulator that suits it."""
    binding = binding or {}
    bound: dict[str, BoundRole] = {}
    problems: list[Problem] = []
    configs = load_instruments() if roles else []
    for role in roles.values():
        try:
            bound[role.name] = _bound(role, binding.get(role.name), configs, fake)
        except Wrong as exc:
            problems.append(exc.problem)
    taken: dict[tuple[str, str], str] = {}
    for name, one in bound.items():
        for output in one.switches:
            other = taken.setdefault((one.unit, output), name)
            if other != name:
                problems.append(Problem(one.role.line, f"{name} and {other} are both {output} of {one.instrument}: an output "
                                                       "can have only one role"))
    return bound, problems


def _bound(role: Role, named: str | None, configs: list[InstrumentConfig], fake: bool) -> BoundRole:
    wanted = named or role.name
    config = find_instrument(wanted, configs=configs)
    if config is not None:
        return _suited(role, config.id, config.model, config)
    if fake and named is None:
        models = _SIMULATED[role.kind]
        if not models:
            raise Wrong(role.line, f"{role.name}: which board? Name its description file: --bind {role.name}=ID")
        for number, model in enumerate(models, 1):
            try:
                return replace(_suited(role, model, model, None), own=True)
            except Wrong:
                if number == len(models):
                    raise
    if fake and get_model(wanted) is not None:
        return _suited(role, wanted, wanted, None)
    if (left := next((e for e in entries_of_unknown_models() if e[0] == wanted), None)) is not None:
        raise Wrong(role.line, f"{role.name}: {wanted} is a {left[1]!r}, and there is no description file for that, or it "
                               "cannot be read")
    known = ", ".join(c.id for c in configs)
    raise Wrong(role.line, f"{role.name}: no instrument is called {wanted!r} (there is: {known})"
                           + ("" if named else f". Say which one it is: --bind {role.name}=ID"))


def _suited(role: Role, instrument: str, model_id: str, config: InstrumentConfig | None) -> BoundRole:
    model, registration = get_model(model_id), REGISTRY.get(model_id)
    if model is None or not _is_a(role.kind, model, registration):
        what = model.display_name if model is not None else model_id
        raise Wrong(role.line, f"{role.name}: {instrument} ({what}) is not {_KIND_NAMES[role.kind]}")
    if role.kind == "io":
        return _with_board(role, instrument, model, config, registration)
    if role.kind not in ("supply", "load"):
        return BoundRole(role, instrument, model, config)
    if registration is None or registration.profile is None:
        raise Wrong(role.line, f"{role.name}: {instrument} ({model.display_name}) has a plugin as its driver. A plan switches "
                               "only supplies and loads with a YAML profile, as only those have the Safe State and are "
                               "switched off when a program fails (K18)")
    try:
        limits = compiled(registration.profile)
    except ValueError as exc:
        raise Wrong(role.line, f"{role.name}: the profile cannot be used: {exc}") from None
    channel = None
    if role.kind == "supply":
        wanted = role.channel or (limits.settable[0] if len(limits.settable) == 1 else None)
        if wanted is None:
            raise Wrong(role.line, f"{role.name}: which channel of {instrument}? channel: {' or '.join(limits.settable)}")
        channel = next((ch for ch in limits.settable if ch.casefold() == wanted.casefold()), None)
        if channel is None:
            raise Wrong(role.channel, f"{role.name}: {instrument} ({model.display_name}) has no channel {wanted!r} that can "
                                      f"be set{nearest(wanted, limits.settable)}")
    return BoundRole(role, instrument, model, config, channel, limits)


def _with_board(role: Role, instrument: str, model: ModelDescription, config: InstrumentConfig | None,
                registration: DriverRegistration | None) -> BoundRole:
    assert registration is not None and registration.io is not None
    try:
        board = registration.io.with_options({} if config is None else config.options_dict)
    except ValueError as exc:
        raise Wrong(role.line, f"{role.name}: {exc}") from None
    known = (*board.outputs, *board.inputs, *board.actions)
    for name in role.uses:
        if name not in known:
            raise Wrong(name, f"{role.name}: {instrument} ({model.display_name}) has no {name!r}{nearest(name, known)}")
    return BoundRole(role, instrument, model, config, board=board)


def _is_a(kind: str, model: ModelDescription, registration: DriverRegistration | None) -> bool:
    can = model.capabilities
    if kind == "meter":
        return model.id in FLUKES or "scalar_meter" in can and not can & {"power_stimulus", "electronic_load",
                                                                               "lcr_sweeper", "waveform_source"}
    if kind == "scope":
        return bool(model.captures)
    if kind == "generator":
        return model.has_generator
    if kind == "io":
        return registration is not None and registration.io is not None
    return {"supply": "power_stimulus", "load": "electronic_load", "lcr": "lcr_sweeper"}[kind] in can
