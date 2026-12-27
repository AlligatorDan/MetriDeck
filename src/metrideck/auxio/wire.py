"""What the service says about an I/O board, read back into the types it was made from (out: `outputs.wire.to_wire`)."""
from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping
from typing import Any, TypeVar

from ..outputs.wire import checked_stop_from
from .messages import Message
from .types import ErrorEntry, IoStop, IoView, Lock, OutputView, Reading, SetResult, Watched

IO_VERSION = 1
CAPABILITY = f"auxio/{IO_VERSION}"

T = TypeVar("T")


def _known(cls: type[T], d: Mapping[str, Any], **parts: Any) -> T:
    """The fields this version knows; `parts` are those that are read back themselves."""
    names = {f.name for f in dataclasses.fields(cls)}           # type: ignore[arg-type]
    return cls(**{**{k: v for k, v in d.items() if k in names}, **parts})


def view_from(d: Mapping[str, Any]) -> IoView:
    last, lock = d["last_error"], d.get("lock")
    return _known(IoView, d, outputs=tuple(_known(OutputView, o) for o in d["outputs"]),
                  inputs=tuple(_known(Reading, r) for r in d["inputs"]), actions=tuple(d["actions"]),
                  last_error=None if last is None else _known(ErrorEntry, last),
                  lock=None if lock is None else _known(Lock, lock))


def set_from(d: Mapping[str, Any]) -> SetResult:
    return SetResult(int(d["serial"]), _known(OutputView, d["output"]), view_from(d["view"]))


def readings_from(d: Mapping[str, Mapping[str, Any]]) -> dict[str, Reading]:
    return {name: _known(Reading, r) for name, r in d.items()}


def errors_from(items: Iterable[Mapping[str, Any]]) -> list[ErrorEntry]:
    return [_known(ErrorEntry, e) for e in items]


def watched_from(d: Mapping[str, Any], messages: Iterable[Mapping[str, Any]]) -> Watched:
    return Watched(view_from(d["view"]), tuple(_known(Message, m) for m in messages), int(d["missed"]))


def stop_from(d: Any, outputs: list[str]) -> IoStop:
    """Never raises: an answer that is not complete and well formed confirms nothing, and every output is `failed`."""
    stop = checked_stop_from(d, outputs)
    return IoStop(stop.revision, stop.results, stop.by, stop.at, stop.record_error)
