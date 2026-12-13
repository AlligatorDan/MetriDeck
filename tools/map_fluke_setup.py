"""Map Fluke ScopeMeter setup nodes (QS/PS) on the bench: watch front-panel changes or write-and-check values.

Two modes:
    python tools/map_fluke_setup.py watch --instrument fluke199c --out DIR
    python tools/map_fluke_setup.py write --instrument fluke199c --out DIR --node 14 --value "2V=01 00" --yes-write

`watch` sends only `QS` (and `IS` on the 199C) and saves each changed setup block as `NN_<label>.bin`
with a line in `out/watch.jsonl`.
`write` requires `--yes-write`, refuses forbidden nodes (default 130, 140), saves a `save_setup` backup
before each `PS`, checks read-back and other nodes, takes a `QP` screenshot, and restores the backup
and stops at the first surprise.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from metrideck import cli_fluke
from metrideck.errors import DsoError, FlukeRejected, RecordingWouldStop
from metrideck.instruments.fluke.codec import edit_setup, parse_setup
from metrideck.instruments.fluke.f123 import Fluke123
from metrideck.instruments.fluke.profiles import PROFILE_123, PROFILE_199C, PROFILES
from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter
from metrideck.instruments.registry import find_instrument

DEFAULT_FORBID: frozenset[int] = frozenset({130, 140})
MANDATORY_IGNORE: dict[str, frozenset[int]] = {
    PROFILE_123.model_id: frozenset({17, 27}),
}


def diff_nodes(before: bytes, after: bytes, ignore: set[int]) -> dict[int, tuple[bytes, bytes]]:
    """Return `{node_id: (before_data, after_data)}` for nodes that changed, skipping `ignore`."""
    before_map = {node.id: node.data for node in parse_setup(before)}
    after_map = {node.id: node.data for node in parse_setup(after)}
    diffs: dict[int, tuple[bytes, bytes]] = {}
    for node_id in sorted(before_map.keys() | after_map.keys()):
        if node_id in ignore:
            continue
        b = before_map.get(node_id, b"")
        a = after_map.get(node_id, b"")
        if b != a:
            diffs[node_id] = (b, a)
    return diffs


def _safe_label(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", text.strip()).strip("_")
    return cleaned or "change"


def _append_jsonl(path: Path, entry: dict) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _next_index(out: Path) -> int:
    highest = -1
    for entry in out.iterdir():
        match = re.match(r"^(\d+)_", entry.name)
        if match:
            highest = max(highest, int(match.group(1)))
    return highest + 1


def _reserve_indexed_file(out: Path, start_idx: int, suffix: str) -> tuple[int, Path]:
    """Atomically reserve `<out>/<idx:02d>_<suffix>` with O_EXCL, advancing `idx` on collision."""
    idx = start_idx
    while True:
        candidate = out / f"{idx:02d}_{suffix}"
        try:
            with candidate.open("x", encoding="utf-8"):
                pass
            return idx, candidate
        except FileExistsError:
            idx += 1


def _unlink_if_empty(path: Path | None) -> None:
    if path is None:
        return
    try:
        if path.exists() and path.stat().st_size == 0:
            path.unlink()
    except OSError:
        pass


def watch(
    meter: FlukeScopeMeter,
    out: Path,
    period_s: float = 3.0,
    label: Callable[[], str] = input,
    *,
    ignore: set[int] = frozenset(),
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Poll `QS` every `period_s` seconds and save each changed block as `NN_<label>.bin`.

    Never sends anything other than `QS` (and `IS` on models where `_check_not_recording` applies).
    """
    out.mkdir(parents=True, exist_ok=True)
    meter._check_not_recording("QS")
    prev_raw = meter.setup().raw
    base_idx, baseline = _reserve_indexed_file(out, _next_index(out), "baseline.bin")
    baseline.write_bytes(prev_raw)
    print(f"baseline saved to {baseline.name} ({len(prev_raw)} bytes)")

    index = base_idx + 1
    try:
        while True:
            sleep(period_s)
            try:
                meter._check_not_recording("QS")
                raw = meter.setup().raw
            except FlukeRejected as exc:
                print(f"poll skipped (QS refused): {exc}", file=sys.stderr)
                continue
            diffs = diff_nodes(prev_raw, raw, set(ignore))
            if not diffs:
                continue
            for node_id, (before_bytes, after_bytes) in diffs.items():
                print(f"  node {node_id}: {before_bytes.hex(' ')} -> {after_bytes.hex(' ')}")
            print("label: ", end="", flush=True)
            raw_label = label()
            index, target = _reserve_indexed_file(out, index, f"{_safe_label(raw_label)}.bin")
            filename = target.name
            target.write_bytes(raw)
            _append_jsonl(
                out / "watch.jsonl",
                {
                    "label": raw_label,
                    "time": datetime.now().isoformat(timespec="seconds"),
                    "file": filename,
                    "changed": {
                        str(nid): {"before": b.hex(" "), "after": a.hex(" ")}
                        for nid, (b, a) in diffs.items()
                    },
                },
            )
            print(f"saved {filename}")
            prev_raw = raw
            index += 1
    except (KeyboardInterrupt, EOFError):
        return


_RESTORE_ATTEMPTS = 3
_RESTORE_BACKOFF_S = (1, 2)


def _validate_recover_register(meter: FlukeScopeMeter, recover_register: int) -> None:
    """Ensure `recover_register` is used only on the verified 199C and within its store_registers."""
    if meter.profile.model_id != PROFILE_199C.model_id:
        raise ValueError(
            f"--recover-register is only supported on {PROFILE_199C.display_name} "
            f"(got {meter.profile.display_name})"
        )
    allowed = meter.profile.store_registers
    if allowed is None or recover_register not in allowed:
        names = f"{allowed[0]}..{allowed[-1]}" if allowed else "none"
        raise ValueError(
            f"--recover-register must be {names} for {meter.profile.display_name}, got {recover_register}"
        )


def _restore_backup(
    meter: FlukeScopeMeter,
    backup_raw: bytes,
    ignored: set[int] | frozenset[int],
    *,
    recover_register: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    """Restore `backup_raw` via `PS`, verify with `QS` read-back, and optionally recover from AUTO."""
    if recover_register is not None:
        _validate_recover_register(meter, recover_register)
    compare_ignore = set(ignored) | {130, 140}
    used_rs = False
    last_reason = ""
    for attempt in range(_RESTORE_ATTEMPTS):
        if attempt:
            sleep(_RESTORE_BACKOFF_S[attempt - 1])
        try:
            meter._check_not_recording("PS")
            if recover_register is not None:
                present_nodes = {n.id: n.data for n in parse_setup(meter.setup().raw)}
                if present_nodes.get(115, b"\x00") != b"\x00":
                    meter.recall_setup(recover_register)
                    meter.arm()
                    used_rs = True
            meter._link.program_setup(backup_raw)
            readback_raw = meter.setup().raw
        except RecordingWouldStop:
            return False, "restore blocked: recording"
        except (FlukeRejected, DsoError, OSError) as exc:
            last_reason = str(exc)
            continue

        diffs = diff_nodes(backup_raw, readback_raw, compare_ignore)
        if not diffs:
            if used_rs:
                return True, f"ok after RS {recover_register} (read back)"
            return True, "ok (read back)"
        last_reason = f"read-back differs on nodes {', '.join(str(nid) for nid in diffs)}"

    return False, f"failed after {_RESTORE_ATTEMPTS} attempts: {last_reason}"


def write_and_check(
    meter: FlukeScopeMeter,
    out: Path,
    node: int,
    values: list[tuple[str, bytes]],
    ignore: set[int],
    screenshot: bool = True,
    *,
    forbid: set[int] | frozenset[int] = DEFAULT_FORBID,
    recover_register: int | None = None,
) -> list[dict]:
    """Write each `(label, data)` to `node`, verify read-back and other nodes, and stop on first surprise."""
    if node in forbid:
        raise ValueError(f"node {node} is forbidden (forbid={sorted(forbid)})")
    if recover_register is not None:
        _validate_recover_register(meter, recover_register)

    out.mkdir(parents=True, exist_ok=True)
    jsonl_path = out / "write.jsonl"
    lines: list[dict] = list()
    ignored = set(ignore) | set(MANDATORY_IGNORE.get(meter.profile.model_id, ()))
    next_idx = max(1, _next_index(out))

    for label, data in values:
        safe = _safe_label(label)
        with meter.hold():
            meter._check_not_recording("QS")
            idx, reserved_backup = _reserve_indexed_file(out, next_idx, f"{safe}_backup.fluke-setup.json")
            next_idx = idx + 1
            try:
                backup_path = meter.save_setup(reserved_backup)
            except BaseException:
                _unlink_if_empty(reserved_backup)
                raise
            backup_raw = bytes.fromhex(json.loads(backup_path.read_text(encoding="utf-8"))["raw_hex"])

            edited = edit_setup(backup_raw, {node: data})
            meter._check_not_recording("PS")

            readback_name: str | None = None
            png_name: str | None = None
            surprise: str | None = None
            fatal_exc: BaseException | None = None
            reserved_png: Path | None = None
            entry: dict | None = None
            try:
                meter._link.program_setup(edited)
                meter._check_not_recording("QS")
                readback = meter.setup().raw
                readback_path = _reserve_indexed_file(out, idx, f"{safe}_readback.bin")[1]
                readback_path.write_bytes(readback)
                readback_name = readback_path.name

                readback_map = {n.id: n.data for n in parse_setup(readback)}
                if readback_map.get(node) != data:
                    actual = readback_map.get(node, b"").hex(" ")
                    surprise = f"node {node} read back {actual} != written {data.hex(' ')}"
                else:
                    other_diffs = diff_nodes(backup_raw, readback, ignored | {node})
                    if other_diffs:
                        changed_desc = ", ".join(
                            f"{nid}: {b.hex(' ')} -> {a.hex(' ')}" for nid, (b, a) in other_diffs.items()
                        )
                        surprise = f"other node(s) changed: {changed_desc}"

                if surprise is None and screenshot:
                    meter._check_not_recording("QP")
                    reserved_png = _reserve_indexed_file(out, idx, f"{safe}.png")[1]
                    png_path = meter.save_screenshot(reserved_png)
                    png_name = png_path.name

                if surprise is None:
                    entry = {
                        "index": idx,
                        "label": label,
                        "node": node,
                        "value_hex": data.hex(" "),
                        "backup": backup_path.name,
                        "readback": readback_name,
                        "screenshot": png_name,
                        "time": datetime.now().isoformat(timespec="seconds"),
                    }
                    try:
                        _append_jsonl(jsonl_path, entry)
                    except BaseException as exc:
                        surprise = f"journal write failed after PS: {exc}"
                        fatal_exc = exc
            except (FlukeRejected, DsoError, OSError) as exc:
                surprise = f"failed after PS: {exc}"
            except BaseException as exc:
                detail = f": {exc}" if str(exc) else ""
                surprise = f"interrupted after PS: {type(exc).__name__}{detail}"
                fatal_exc = exc

            if surprise is not None:
                restored = False
                restore_outcome = "restore interrupted"
                try:
                    restored, restore_outcome = _restore_backup(
                        meter, backup_raw, ignored, recover_register=recover_register
                    )
                finally:
                    entry = {
                        "index": idx,
                        "label": label,
                        "node": node,
                        "value_hex": data.hex(" "),
                        "backup": backup_path.name,
                        "readback": readback_name,
                        "screenshot": png_name,
                        "surprise": surprise,
                        "restored": restored,
                        "restore_outcome": restore_outcome,
                        "time": datetime.now().isoformat(timespec="seconds"),
                    }
                    lines.append(entry)
                    try:
                        _append_jsonl(jsonl_path, entry)
                    except Exception as journal_exc:
                        print(f"warning: failed to write {jsonl_path}: {journal_exc}", file=sys.stderr)
                    try:
                        _unlink_if_empty(reserved_png)
                    except OSError:
                        pass
                if fatal_exc is not None:
                    raise fatal_exc
                return lines

            assert entry is not None
            lines.append(entry)
            print(f"[{idx}] {label}: node {node} = {data.hex(' ')} ok")

    return lines


def _parse_int_set(spec: str) -> set[int]:
    if not spec.strip():
        return set()
    return {int(part.strip()) for part in spec.split(",") if part.strip()}


def _parse_int_set_arg(spec: str) -> set[int]:
    try:
        return _parse_int_set(spec)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid node id list {spec!r}: {exc}") from exc


def _parse_register_arg(spec: str) -> int:
    try:
        reg = int(spec)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid register {spec!r}: {exc}") from exc
    if not 1 <= reg <= 15:
        raise argparse.ArgumentTypeError(f"register must be 1..15, got {reg}")
    return reg


def _parse_value_spec(spec: str) -> tuple[str, bytes]:
    if "=" not in spec:
        raise ValueError(f"expected LABEL=HEXBYTES, got {spec!r}")
    label, hex_part = spec.split("=", 1)
    return label.strip(), bytes.fromhex(hex_part.strip())


def _open_meter(
    *,
    instrument: str | None,
    direct: bool,
    port: str | None,
    model: str | None,
    wait_s: float | None,
) -> FlukeScopeMeter:
    if direct:
        if not port:
            raise ValueError("--port is required with --direct")
        entry = find_instrument(instrument) if instrument else None
        model_id = entry.model if entry is not None else (model or PROFILE_123.model_id)
        profile = PROFILES.get(model_id, PROFILE_123)
        if profile is not PROFILE_123 and entry is None:
            return cli_fluke._direct_meter(port, profile)
        return cli_fluke._direct_meter_for(profile, entry, port)
    if not instrument:
        raise ValueError("--instrument is required (or pass --direct --port COMx)")
    config = find_instrument(instrument)
    if config is None:
        raise ValueError(f"unknown instrument {instrument!r}")
    cls = Fluke123 if config.model == PROFILE_123.model_id else FlukeScopeMeter
    return cls.connect(config.id, name="map_fluke_setup", wait_s=wait_s, expect_port=config.port)


def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--instrument", help="configured instrument id (service path, default)")
    common.add_argument("--direct", action="store_true", help="open --port directly without the service")
    common.add_argument("--port", help="serial port for --direct (e.g. COM6)")
    common.add_argument("--model", choices=sorted(PROFILES), default=PROFILE_123.model_id,
                        help="model profile for --direct when --instrument is omitted")
    common.add_argument("--wait", type=float, default=None, help="seconds to wait for the meter")
    common.add_argument("--out", type=Path, required=True, help="output directory")
    common.add_argument("--ignore", type=_parse_int_set_arg, default=None,
                        help="comma-separated node ids to ignore in diffs (default: 17,27 on 123)")

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="mode", required=True)

    watch_p = sub.add_parser("watch", parents=[common], help="poll QS and save changed blocks")
    watch_p.add_argument("--period", type=float, default=3.0, help="poll interval in seconds (default: 3.0)")

    write_p = sub.add_parser("write", parents=[common], help="write candidate values to one node and check")
    write_p.add_argument("--node", type=int, required=True, help="setup node id to edit")
    write_p.add_argument("--value", action="append", required=True, metavar="LABEL=HEX",
                         help="candidate value as LABEL=HEXBYTES (repeatable)")
    write_p.add_argument("--forbid", type=_parse_int_set_arg, default="130,140",
                         help="comma-separated forbidden node ids (default: 130,140)")
    write_p.add_argument("--no-screenshot", action="store_true", help="skip QP screenshot")
    write_p.add_argument("--recover-register", type=_parse_register_arg, default=None, metavar="N",
                         help="setup register (1..15) to recall with RS+AT if restore finds AUTO on")
    write_p.add_argument("--yes-write", action="store_true", help="required confirmation to send PS")

    args = parser.parse_args(argv)

    if args.mode == "write":
        if not args.yes_write:
            parser.error("--yes-write is required for write mode")
        forbid = args.forbid
        if args.node in forbid:
            parser.error(f"node {args.node} is forbidden (--forbid {sorted(forbid)})")
        try:
            values = [_parse_value_spec(spec) for spec in args.value]
        except ValueError as exc:
            parser.error(str(exc))

    try:
        meter = _open_meter(
            instrument=args.instrument,
            direct=args.direct,
            port=args.port,
            model=args.model,
            wait_s=args.wait,
        )
    except ValueError as exc:
        parser.error(str(exc))

    try:
        if args.mode == "write" and args.recover_register is not None:
            try:
                _validate_recover_register(meter, args.recover_register)
            except ValueError as exc:
                parser.error(str(exc))

        if args.ignore is not None:
            ignore = args.ignore
        elif meter.profile is PROFILE_123:
            ignore = {17, 27}
        else:
            ignore = set()

        if args.mode == "watch":
            watch(meter, args.out, period_s=args.period, ignore=ignore)
        else:
            lines = write_and_check(
                meter,
                args.out,
                args.node,
                values,
                ignore=ignore,
                screenshot=not args.no_screenshot,
                forbid=forbid,
                recover_register=args.recover_register,
            )
            if lines and "surprise" in lines[-1]:
                print(f"stopped on surprise: {lines[-1]['surprise']}", file=sys.stderr)
                return 1
    finally:
        meter.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
