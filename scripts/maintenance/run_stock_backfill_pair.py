"""Run the existing money-flow and market-indicator backfills as one named batch."""

from __future__ import annotations

import argparse
from datetime import date
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile


RECEIPT_VERSION = 1
BATCH_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
STAGES = ("money_flow", "market_indicators")


def _date(value: str) -> str:
    if re.fullmatch(r"[0-9]{8}", value) is None:
        raise argparse.ArgumentTypeError("expected a date in YYYYMMDD format")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("invalid calendar date") from exc
    return value


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Supply the same ID and arguments to read a completed batch or resume after a "
            "confirmed money-flow success. A failed or unconfirmed worker needs reconciliation "
            "before any new dispatch."
        ),
        allow_abbrev=False,
    )
    parser.add_argument("--batch-id", required=True, help="stable ID for this batch")
    parser.add_argument("--start-date", type=_date, required=True)
    parser.add_argument("--end-date", type=_date, required=True)
    parser.add_argument("--money-flow-state", required=True, help="absolute state file path")
    parser.add_argument("--market-indicators-state", required=True, help="absolute state file path")
    return parser.parse_args()


def _file_path(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or value.endswith("/"):
        raise ValueError("an absolute file path is required")
    path = path.resolve()
    if path.exists() and not path.is_file():
        raise ValueError(f"expected a regular file: {path}")
    if any(parent.exists() and not parent.is_dir() for parent in path.parents):
        raise ValueError(f"file path has a non-directory parent: {path}")
    return path


def _overlap(first: Path, second: Path) -> bool:
    return (
        first.is_relative_to(second)
        or second.is_relative_to(first)
        or (first.is_file() and second.is_file() and first.samefile(second))
    )


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _receipt_directory(directory: Path) -> None:
    directory.parent.mkdir(exist_ok=True)
    _sync_directory(directory.parent.parent)
    directory.mkdir(mode=0o700, exist_ok=True)
    status = directory.lstat()
    if (
        not stat.S_ISDIR(status.st_mode)
        or status.st_uid != os.geteuid()
        or status.st_mode & 0o077
    ):
        raise ValueError(f"receipt directory must be private and owned by the launcher: {directory}")
    _sync_directory(directory.parent)


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _read_receipt(path: Path, identity: dict[str, str]) -> str | None:
    try:
        status = path.lstat()
    except FileNotFoundError:
        return None
    if (
        not stat.S_ISREG(status.st_mode)
        or status.st_uid != os.geteuid()
        or status.st_mode & 0o077
    ):
        raise ValueError(f"receipt must be a private regular file: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
    except ValueError as exc:
        raise ValueError(f"malformed batch receipt: {path}") from exc
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "identity", "phase", "exit_code"}
        or type(value["version"]) is not int
        or value["version"] != RECEIPT_VERSION
    ):
        raise ValueError(f"unsupported batch receipt: {path}")
    phase, exit_code = value["phase"], value["exit_code"]
    if phase in ("money_flow_intent", "market_indicators_intent"):
        valid_exit = exit_code is None
    elif phase in ("money_flow_succeeded", "complete"):
        valid_exit = type(exit_code) is int and exit_code == 0
    elif phase in ("money_flow_failed", "market_indicators_failed"):
        valid_exit = type(exit_code) is int and 0 < exit_code <= 255
    else:
        valid_exit = False
    if not valid_exit:
        raise ValueError(f"invalid phase or exit code in batch receipt: {path}")
    if value["identity"] != identity:
        raise ValueError(f"different batch identity in receipt: {path}")
    return phase


def _save_receipt(
    path: Path, identity: dict[str, str], phase: str, exit_code: int | None
) -> None:
    value = {
        "version": RECEIPT_VERSION,
        "identity": identity,
        "phase": phase,
        "exit_code": exit_code,
    }
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.stem}-", delete=False
    ) as stream:
        pending = Path(stream.name)
        try:
            json.dump(value, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(pending, path)
            _sync_directory(path.parent)
        finally:
            pending.unlink(missing_ok=True)


def _run_batch(path: Path, identity: dict[str, str], environment: dict[str, str]) -> int:
    phase = _read_receipt(path, identity)
    if phase == "complete":
        print(f"Batch already complete: {path}", flush=True)
        return 0
    if phase is not None and phase.endswith("_intent"):
        raise ValueError(f"worker outcome unknown ({phase}); reconcile the batch receipt: {path}")
    if phase is not None and phase.endswith("_failed"):
        raise ValueError(f"worker failed ({phase}); reconcile the batch receipt: {path}")

    stages = STAGES if phase is None else STAGES[1:]
    for stage in stages:
        wrapper = Path(__file__).resolve().with_name(f"run_stock_{stage}_backfill.sh")
        prefix = "MARKETHUB_" + stage.upper()
        worker_environment = environment | {
            prefix + "_START_DATE": identity["start_date"],
            prefix + "_END_DATE": identity["end_date"],
            prefix + "_STATE_PATH": identity[f"{stage}_state"],
        }
        # Persist the intent before dispatch. If interrupted, the result must be reconciled.
        _save_receipt(path, identity, f"{stage}_intent", None)
        result = subprocess.run([str(wrapper)], env=worker_environment, check=False)
        code = result.returncode
        if code:
            exit_code = 128 - code if code < 0 else code
            _save_receipt(path, identity, f"{stage}_failed", exit_code)
            print(f"Batch worker failed ({stage}, exit {exit_code}): {path}", file=sys.stderr)
            return exit_code
        phase = "money_flow_succeeded" if stage == "money_flow" else "complete"
        _save_receipt(path, identity, phase, 0)

    print(f"Batch complete: {path}", flush=True)
    return 0


def main() -> int:
    args = _arguments()
    try:
        if BATCH_ID.fullmatch(args.batch_id) is None:
            raise ValueError("batch ID must contain 1–64 ASCII letters, digits, underscores or hyphens")
        if args.start_date > args.end_date:
            raise ValueError("start date must not follow end date")
        root = Path(os.environ.get("MARKETHUB_RUNTIME_ROOT", ""))
        if not root.is_absolute() or not root.is_dir():
            raise ValueError("MARKETHUB_RUNTIME_ROOT must name an existing absolute directory")
        root = root.resolve()
        audit = root / "audit"
        directory = audit / "stock-backfill-batches"
        if audit.resolve() != audit:
            raise ValueError(f"expected a real audit directory: {audit}")
        lock = _file_path(
            os.environ.get("MARKETHUB_STOCK_BAR_MAINTENANCE_LOCK", "")
            or str(audit / "stock-bar-maintenance.lock")
        )
        money = _file_path(args.money_flow_state)
        indicators = _file_path(args.market_indicators_state)
        if _overlap(lock, directory) or any(
            _overlap(state, directory) or _overlap(state, lock) for state in (money, indicators)
        ) or _overlap(money, indicators):
            raise ValueError("worker state, maintenance lock, and batch receipt paths must be distinct")

        identity = {
            "batch_id": args.batch_id,
            "start_date": args.start_date,
            "end_date": args.end_date,
            "money_flow_state": str(money),
            "market_indicators_state": str(indicators),
            "maintenance_lock": str(lock),
        }
        environment = dict(os.environ) | {
            "MARKETHUB_RUNTIME_ROOT": str(root),
            "MARKETHUB_STOCK_BAR_MAINTENANCE_LOCK": str(lock),
        }
        _receipt_directory(directory)
        path = directory / f"{args.batch_id}.json"
        descriptor = os.open(
            path.with_suffix(".lock"),
            os.O_WRONLY | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
        )
        try:
            status = os.fstat(descriptor)
            if not stat.S_ISREG(status.st_mode) or status.st_uid != os.geteuid() or status.st_mode & 0o077:
                raise ValueError("batch lock must be a private regular file")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print(f"Batch busy: {args.batch_id}", file=sys.stderr)
                return 75
            return _run_batch(path, identity, environment)
        finally:
            os.close(descriptor)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Stock backfill batch: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
