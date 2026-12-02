"""Run the existing money-flow and market-indicator backfills as one named batch."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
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
from typing import NamedTuple
from uuid import uuid4


RECEIPT_VERSION = 1
BATCH_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
LOCK_BUSY_RESPONSE = b"shared-lock-busy\n"
BATCH_ENV_OPTIONS = (
    ("--batch-id", "MARKETHUB_STOCK_BACKFILL_BATCH_ID"),
    ("--start-date", "MARKETHUB_STOCK_BACKFILL_BATCH_START_DATE"),
    ("--end-date", "MARKETHUB_STOCK_BACKFILL_BATCH_END_DATE"),
    ("--money-flow-state", "MARKETHUB_STOCK_BACKFILL_BATCH_MONEY_FLOW_STATE_PATH"),
    ("--market-indicators-state", "MARKETHUB_STOCK_BACKFILL_BATCH_MARKET_INDICATORS_STATE_PATH"),
)
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
PENDING = "pending"


class Stage(NamedTuple):
    name: str
    intent: str
    success: str
    failure: str


STAGES = (
    Stage("money_flow", "money_flow_intent", "money_flow_succeeded", "money_flow_failed"),
    Stage("market_indicators", "market_indicators_intent", "complete", "market_indicators_failed"),
)
PHASES = {PENDING: "pending"}
for stage in STAGES:
    PHASES[stage.intent] = "intent"
    PHASES[stage.success] = "success"
    PHASES[stage.failure] = "failure"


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
            "before any new dispatch. With no arguments, a service may set all five "
            "MARKETHUB_STOCK_BACKFILL_BATCH_* variables."
        ),
        allow_abbrev=False,
    )
    parser.add_argument("--batch-id", required=True, help="stable ID for this batch")
    parser.add_argument("--start-date", type=_date, required=True)
    parser.add_argument("--end-date", type=_date, required=True)
    parser.add_argument("--money-flow-state", required=True, help="absolute state file path")
    parser.add_argument("--market-indicators-state", required=True, help="absolute state file path")
    argv = sys.argv[1:]
    if not argv:
        values = [(option, key, os.environ.get(key)) for option, key in BATCH_ENV_OPTIONS]
        if any(value is not None for _, _, value in values):
            missing = [key for _, key, value in values if value is None or not value.strip()]
            if missing:
                parser.error("set these required batch environment variables\n" + ", ".join(missing))
            argv = [f"{option}={value}" for option, _, value in values]
    return parser.parse_args(argv)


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


@contextmanager
def _receipt_directory(root: Path):
    for parent in reversed(root.parents):
        status = parent.stat()
        if status.st_uid not in (0, os.geteuid()) or (
            status.st_mode & 0o022 and not status.st_mode & stat.S_ISVTX
        ):
            raise ValueError(f"runtime ancestor can be replaced by another user: {parent}")

    root_fd = os.open(root, DIRECTORY_FLAGS)
    try:
        status = os.fstat(root_fd)
        if status.st_uid != os.geteuid() or status.st_mode & 0o022:
            raise ValueError(f"runtime root must be owned and writable only by the launcher: {root}")
        name = "stock-backfill-batches"
        try:
            os.mkdir(name, mode=0o700, dir_fd=root_fd)
        except FileExistsError:
            pass
        os.fsync(root_fd)
        directory_fd = os.open(name, DIRECTORY_FLAGS, dir_fd=root_fd)
        try:
            status = os.fstat(directory_fd)
            if status.st_uid != os.geteuid() or status.st_mode & 0o077:
                raise ValueError(f"receipt directory must be private and owned by the launcher: {root / name}")
            yield directory_fd
        finally:
            os.close(directory_fd)
    finally:
        os.close(root_fd)



def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _read_receipt(directory_fd: int, path: Path, identity: dict[str, str]) -> str:
    try:
        descriptor = os.open(path.name, FILE_READ_FLAGS, dir_fd=directory_fd)
    except FileNotFoundError:
        return PENDING
    with os.fdopen(descriptor, encoding="utf-8") as stream:
        status = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(status.st_mode)
            or status.st_uid != os.geteuid()
            or status.st_mode & 0o077
            or status.st_nlink != 1
        ):
            raise ValueError(f"receipt must be a private regular file: {path}")
        try:
            value = json.load(stream, object_pairs_hook=_unique_keys)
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
    status = PHASES.get(phase) if isinstance(phase, str) else None
    if status in ("pending", "intent"):
        valid_exit = exit_code is None
    elif status == "success":
        valid_exit = type(exit_code) is int and exit_code == 0
    elif status == "failure":
        valid_exit = type(exit_code) is int and 0 < exit_code <= 255
    else:
        valid_exit = False
    if not valid_exit:
        raise ValueError(f"invalid phase or exit code in batch receipt: {path}")
    if value["identity"] != identity:
        raise ValueError(f"different batch identity in receipt: {path}")
    return phase


def _save_receipt(
    directory_fd: int, path: Path, identity: dict[str, str], phase: str, exit_code: int | None
) -> None:
    value = {
        "version": RECEIPT_VERSION,
        "identity": identity,
        "phase": phase,
        "exit_code": exit_code,
    }
    pending = f".{path.stem}-{uuid4().hex}.tmp"
    descriptor = os.open(
        pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory_fd
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, path.name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        os.fsync(directory_fd)
    finally:
        try:
            os.unlink(pending, dir_fd=directory_fd)
        except FileNotFoundError:
            pass


def _run_worker(wrapper: Path, environment: dict[str, str]) -> tuple[int, bool]:
    with tempfile.TemporaryFile() as lock_status:
        # The existing wrappers use descriptor 9 for the shared writer lock.
        status_fd = fcntl.fcntl(lock_status.fileno(), fcntl.F_DUPFD_CLOEXEC, 10)
        try:
            result = subprocess.run(
                [str(wrapper)],
                env=environment | {"MARKETHUB_BACKFILL_LOCK_STATUS_FD": str(status_fd)},
                pass_fds=(status_fd,),
                check=False,
            )
        finally:
            os.close(status_fd)
        lock_status.seek(0)
        return (
            result.returncode,
            result.returncode == 75 and lock_status.read(len(LOCK_BUSY_RESPONSE) + 1) == LOCK_BUSY_RESPONSE,
        )


def _run_batch(
    directory_fd: int, path: Path, identity: dict[str, str], environment: dict[str, str]
) -> int:
    phase = _read_receipt(directory_fd, path, identity)
    if phase == STAGES[-1].success:
        print(f"Batch already complete: {path}", flush=True)
        return 0
    if PHASES[phase] == "intent":
        raise ValueError(f"worker outcome unknown ({phase}); reconcile the batch receipt: {path}")
    if PHASES[phase] == "failure":
        raise ValueError(f"worker failed ({phase}); reconcile the batch receipt: {path}")

    stages = STAGES if phase == PENDING else STAGES[1:]
    for stage in stages:
        wrapper = Path(__file__).resolve().with_name(f"run_stock_{stage.name}_backfill.sh")
        prefix = "MARKETHUB_" + stage.name.upper()
        worker_environment = environment | {
            prefix + "_START_DATE": identity["start_date"],
            prefix + "_END_DATE": identity["end_date"],
            prefix + "_STATE_PATH": identity[f"{stage.name}_state"],
        }
        # Persist intent before dispatch. An interruption requires reconciliation.
        _save_receipt(directory_fd, path, identity, stage.intent, None)
        code, lock_busy = _run_worker(wrapper, worker_environment)
        if lock_busy:
            # The wrapper reported contention before dispatching its worker.
            _save_receipt(directory_fd, path, identity, phase, None if phase == PENDING else 0)
            return code
        if code:
            exit_code = 128 - code if code < 0 else code
            _save_receipt(directory_fd, path, identity, stage.failure, exit_code)
            print(f"Batch worker failed ({stage.name}, exit {exit_code}): {path}", file=sys.stderr)
            return exit_code
        phase = stage.success
        _save_receipt(directory_fd, path, identity, phase, 0)

    print(f"Batch complete: {path}", flush=True)
    return 0


def _with_batch_lock(
    directory_fd: int, path: Path, identity: dict[str, str], environment: dict[str, str]
) -> int:
    descriptor = os.open(
        path.with_suffix(".lock").name,
        os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
        dir_fd=directory_fd,
    )
    try:
        status = os.fstat(descriptor)
        if (
            not stat.S_ISREG(status.st_mode)
            or status.st_uid != os.geteuid()
            or status.st_mode & 0o077
            or status.st_nlink != 1
        ):
            raise ValueError("batch lock must be a private regular file")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"Batch busy: {identity['batch_id']}", file=sys.stderr)
            return 75
        return _run_batch(directory_fd, path, identity, environment)
    finally:
        os.close(descriptor)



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
        directory = root / "stock-backfill-batches"
        lock = _file_path(
            os.environ.get("MARKETHUB_STOCK_BAR_MAINTENANCE_LOCK", "")
            or str(root / "audit" / "stock-bar-maintenance.lock")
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
        with _receipt_directory(root) as directory_fd:
            path = directory / f"{args.batch_id}.json"
            return _with_batch_lock(directory_fd, path, identity, environment)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Stock backfill batch: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
