"""Run the existing money-flow and market-indicator backfills as one named batch."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import date
import fcntl
from hashlib import sha256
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


# The wrapper uses isolated Python. Load only the helper installed next to this entry point.
sys.path.append(str(Path(__file__).resolve().parent))
from backfill_contracts import (
    EXPECTED_CHECKPOINT_ENV,
    FILE_DISPATCH_FD_ENV,
    FILE_INPUT_ENV,
    FILE_INPUT_SHA256_ENV,
    FILE_INTENT_ENV,
    FILE_INTENT_SHA256_ENV,
    FUNDED_SCOPE_RECEIPT_ENV,
    FUNDED_SCOPE_RECEIPT_SHA256_ENV,
    MARKET_SCOPE,
    ORDINARY_A_SHARE_FILTER,
    WORKER_RUN_ID_ENV,
    active_stock_universe,
    backfill_file_rows,
    eligible_active_trade_dates,
    read_backfill_file,
    read_paired_worker_checkpoint,
    require_complete_rows,
    require_dated_financial_fact_scope,
    require_non_tushare_source_package,
    stock_universe_digest,
    unique_json_keys,
    validate_completed_trade_dates,
    validate_money_flow_fact_digests,
    validate_stock_universes,
)
from backfill_source_approval import (
    APPROVAL_PATH_ENV,
    APPROVAL_PIN_ENV,
    APPROVAL_RAW_ENV,
    APPROVED_DAY,
    includes_approved_day,
    require_approved_stock_scope,
    review_source_approval,
)


FILE_RECEIPT_VERSION = 5
RECEIPT_VERSION = 7
ATOMIC_RECEIPT_VERSION = 8
BATCH_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
LOCK_BUSY_RESPONSE = b"shared-lock-busy\n"
CHECKPOINT_RESPONSE = re.compile(rb"checkpoint-sha256 ([0-9a-f]{64})\n")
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
FUNDED_PHASES = frozenset((STAGES[0].success, STAGES[1].intent, STAGES[1].failure, STAGES[1].success))


class BatchProgress(NamedTuple):
    phase: str
    funded_scope: dict[str, str]
    funded_money_flow_fact_digests: dict[str, str]
    source_approval_sha256: str | None = None
    receipt_version: int | None = None
    financial_review: dict[str, str] | None = None


def _date(value: str) -> str:
    if re.fullmatch(r"[0-9]{8}", value) is None:
        raise argparse.ArgumentTypeError("expected a date in YYYYMMDD format")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("invalid calendar date") from exc
    return value


def _batch_identity_sha256(identity: dict[str, str]) -> str:
    return sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Supply the same ID and arguments to read a completed batch or resume after a "
            "confirmed money-flow success. A failed or unconfirmed worker needs reconciliation "
            "before any new dispatch. Each newly dispatched stage requires a new worker state file. "
            "The indicator stage uses the money-flow dates and stock universes recorded in the batch receipt. "
            "Without an input bundle, set MARKETHUB_MONEY_FLOW_SOURCE_PACKAGE and "
            "MARKETHUB_MARKET_INDICATORS_SOURCE_PACKAGE to the enabled online sources. "
            "With --inspect and the original input SHA-256, the launcher prints the receipt phase and "
            "per-date fact comparison as JSON. This reports the current database snapshot. "
            "With no arguments, a service may set all five "
            "MARKETHUB_STOCK_BACKFILL_BATCH_* variables."
        ),
        allow_abbrev=False,
    )
    parser.add_argument("--batch-id", required=True, help="stable ID for this batch")
    parser.add_argument("--start-date", type=_date, required=True)
    parser.add_argument("--end-date", type=_date, required=True)
    parser.add_argument("--money-flow-state", required=True, help="absolute state file path")
    parser.add_argument("--market-indicators-state", required=True, help="absolute state file path")
    parser.add_argument("--input-bundle", help="absolute path to a dated money-flow and indicator dataset")
    parser.add_argument("--input-sha256", help="SHA-256 of --input-bundle")
    parser.add_argument("--source-approval", help="absolute path to the independent target-day source approval")
    parser.add_argument("--source-approval-sha256", help="independently retained SHA-256 of --source-approval")
    parser.add_argument("--source-raw-directory", help="absolute directory containing the approved raw source files")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--inspect", action="store_true",
        help="compare an existing file-backed batch and its facts in a read-only database snapshot",
    )
    mode.add_argument(
        "--check-input", action="store_true",
        help=(
            "validate both stages of a pinned file in one read-only snapshot without dispatch. "
            "Supply the source approval options to verify the dated source evidence as well."
        ),
    )
    argv = sys.argv[1:]
    if not argv:
        values = [(option, key, os.environ.get(key)) for option, key in BATCH_ENV_OPTIONS]
        if any(value is not None for _, _, value in values):
            missing = [key for _, key, value in values if value is None or not value.strip()]
            if missing:
                parser.error("set these required batch environment variables\n" + ", ".join(missing))
            argv = [f"{option}={value}" for option, _, value in values]
    return parser.parse_args(argv)


def _file_path(value: str, *, resolve_leaf: bool = True) -> Path:
    path = Path(value)
    if not path.is_absolute() or value.endswith("/"):
        raise ValueError("an absolute file path is required")
    path = path.resolve() if resolve_leaf else path.parent.resolve() / path.name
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
def _receipt_directory(root: Path, *, create: bool = True):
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
        if create:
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



def _read_receipt(
    directory_fd: int, path: Path, identity: dict[str, str], *, inspecting: bool = False,
) -> BatchProgress:
    try:
        descriptor = os.open(path.name, FILE_READ_FLAGS, dir_fd=directory_fd)
    except FileNotFoundError:
        return BatchProgress(PENDING, {}, {})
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
            value = json.load(stream, object_pairs_hook=unique_json_keys)
        except ValueError as exc:
            raise ValueError(f"malformed batch receipt: {path}") from exc
    if (
        not isinstance(value, dict)
        or type(value.get("version")) is not int
        or value["version"] not in (1, 2, 3, 4, 5, 6, RECEIPT_VERSION, ATOMIC_RECEIPT_VERSION)
    ):
        raise ValueError(f"unsupported batch receipt: {path}")
    version = value["version"]
    fields = {"version", "identity", "phase", "exit_code"}
    if version == 4:
        fields.add("money_flow_completed_dates")
    elif version == FILE_RECEIPT_VERSION:
        fields.add("money_flow_scope")
        if "input_sha256" in identity and value.get("phase") in tuple(stage.intent for stage in STAGES):
            worker_run_id = value.get("file_input_worker_run_id")
            dispatch = value.get("file_input_dispatch")
            if (not isinstance(worker_run_id, str) or re.fullmatch(r"[0-9a-f]{32}", worker_run_id) is None
                    or not isinstance(dispatch, list) or len(dispatch) != 2
                    or any(type(item) is not int or item <= 0 for item in dispatch)):
                raise ValueError(f"file-backed batch intent is missing its dispatch identity: {path}")
            fields.update(("file_input_worker_run_id", "file_input_dispatch"))
    elif version == ATOMIC_RECEIPT_VERSION:
        fields.update(("money_flow_scope", "financial_review"))
    elif version in (6, RECEIPT_VERSION):
        fields.update(("money_flow_scope", "source_packages"))
        if version == RECEIPT_VERSION:
            fields.add("money_flow_fact_digests")
        packages = value.get("source_packages")
        expected_packages = {
            stage.name: require_non_tushare_source_package(identity.get(f"{stage.name}_source_package", ""))
            for stage in STAGES
        }
        if packages != expected_packages:
            raise ValueError(f"batch source packages differ from its identity: {path}")
    if set(value) != fields:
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
    stored_identity = value["identity"]
    if not isinstance(stored_identity, dict):
        raise ValueError(f"invalid batch receipt identity: {path}")
    approval_pin = stored_identity.get("source_approval_sha256")
    if "source_approval_sha256" in stored_identity:
        if (version not in (FILE_RECEIPT_VERSION, ATOMIC_RECEIPT_VERSION) or not isinstance(approval_pin, str)
                or re.fullmatch(r"[0-9a-f]{64}", approval_pin) is None
                or stored_identity.get("market_scope") != MARKET_SCOPE
                or stored_identity.get("start_date") != APPROVED_DAY or stored_identity.get("end_date") != APPROVED_DAY
                or "input_sha256" not in stored_identity):
            raise ValueError(f"invalid source approval identity in batch receipt: {path}")
        if inspecting:
            stored_identity = {key: item for key, item in stored_identity.items() if key != "source_approval_sha256"}
    legacy_scope = stored_identity != identity
    if legacy_scope:
        prior = {key: item for key, item in identity.items() if key != "market_scope"}
        if stored_identity != prior:
            raise ValueError(f"different batch identity in receipt: {path}")
    if version == ATOMIC_RECEIPT_VERSION:
        from atomic_stock_finance import FINANCIAL_REVIEW_FIELDS

        review = value["financial_review"]
        if (phase != STAGES[-1].success or legacy_scope or approval_pin is None
                or not isinstance(review, dict) or set(review) != set(FINANCIAL_REVIEW_FIELDS)
                or any(not isinstance(pin, str) or re.fullmatch(r"[0-9a-f]{64}", pin) is None for pin in review.values())
                or review["batch_identity_sha256"] != _batch_identity_sha256(value["identity"])
                or review["source_approval_sha256"] != approval_pin
                or review["input_sha256"] != identity.get("input_sha256")
                or value["money_flow_scope"] != {APPROVED_DAY: review["stock_universe_sha256"]}):
            raise ValueError(f"invalid atomic financial review in batch receipt: {path}")
        return BatchProgress(phase, value["money_flow_scope"], {}, approval_pin, version, review)
    if version == 1 and phase != PENDING:
        raise ValueError(f"receipt predates fresh worker-state validation; reconcile it: {path}")
    if version == 6 and phase in FUNDED_PHASES:
        raise ValueError(f"online receipt lacks a verified money-flow fact digest; reconcile it: {path}")
    if version <= 4:
        if phase in FUNDED_PHASES:
            raise ValueError(f"legacy receipt has unverified stock universes; reconcile it: {path}")
        return BatchProgress(phase, {}, {}, approval_pin, version)
    scope = value["money_flow_scope"]
    fact_digests = value.get("money_flow_fact_digests", {})
    if phase not in FUNDED_PHASES:
        if scope != {} or fact_digests != {}:
            raise ValueError(f"unexpected money-flow evidence in batch receipt: {path}")
        return BatchProgress(phase, {}, {}, approval_pin, version)
    if not isinstance(scope, dict):
        raise ValueError(f"invalid money-flow scope in batch receipt: {path}")
    dates = validate_completed_trade_dates(list(scope), identity["start_date"], identity["end_date"], path)
    scope = validate_stock_universes(scope, dates)
    if version == RECEIPT_VERSION:
        fact_digests = validate_money_flow_fact_digests(fact_digests, dates)
    if legacy_scope:
        # Completed batches otherwise return success without launching a worker.
        # Reuse an older receipt only when every funded day proves the same scope.
        with _read_only_snapshot() as cursor:
            eligible = eligible_active_trade_dates(
                identity["start_date"], identity["end_date"], cursor=cursor,
            )
            if set(eligible) != set(scope):
                raise ValueError(f"legacy batch dates differ from SHSE/SZSE; reconcile it: {path}")
            for day, digest in scope.items():
                if stock_universe_digest(active_stock_universe(day, cursor=cursor)) != digest:
                    raise ValueError(
                        f"legacy batch stock scope differs from SHSE/SZSE; reconcile it: {path}"
                    )
    return BatchProgress(phase, scope, fact_digests, approval_pin, version)


def _save_receipt(
    directory_fd: int, path: Path, identity: dict[str, str], phase: str, exit_code: int | None,
    funded_scope: dict[str, str], funded_money_flow_fact_digests: dict[str, str] | None = None,
    *, file_dispatch: tuple[str, int] | None = None,
) -> str:
    value = {
        "version": FILE_RECEIPT_VERSION,
        "identity": identity,
        "phase": phase,
        "exit_code": exit_code,
        "money_flow_scope": funded_scope,
    }
    if f"{STAGES[0].name}_source_package" in identity:
        value["version"] = RECEIPT_VERSION
        value["money_flow_fact_digests"] = funded_money_flow_fact_digests or {}
        value["source_packages"] = {
            stage.name: identity[f"{stage.name}_source_package"]
            for stage in STAGES
        }
    if file_dispatch is not None:
        worker_run_id, fd = file_dispatch
        status = os.fstat(fd)
        value["file_input_worker_run_id"] = worker_run_id
        value["file_input_dispatch"] = [status.st_dev, status.st_ino]
    return _write_receipt(directory_fd, path, value)


def _write_receipt(directory_fd: int, path: Path, value: dict) -> str:
    data = (json.dumps(value, indent=2) + "\n").encode("ascii")
    pending = f".{path.stem}-{uuid4().hex}.tmp"
    descriptor = os.open(
        pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory_fd
    )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, path.name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        os.fsync(directory_fd)
    finally:
        try:
            os.unlink(pending, dir_fd=directory_fd)
        except FileNotFoundError:
            pass
    return sha256(data).hexdigest()


@contextmanager
def _open_file_dispatch(enabled: bool):
    if not enabled:
        yield None
        return
    read_fd, write_fd = os.pipe()
    try:
        inherited_fd = fcntl.fcntl(read_fd, fcntl.F_DUPFD_CLOEXEC, 10)
        try:
            yield inherited_fd
        finally:
            os.close(inherited_fd)
    finally:
        os.close(read_fd)
        os.close(write_fd)


def _run_worker(wrapper: Path, environment: dict[str, str]) -> tuple[int, bool, str | None]:
    with tempfile.TemporaryFile() as lock_status:
        # The existing wrappers use descriptor 9 for the shared writer lock.
        status_fd = fcntl.fcntl(lock_status.fileno(), fcntl.F_DUPFD_CLOEXEC, 10)
        try:
            inherited = (status_fd,)
            if environment.get(FILE_DISPATCH_FD_ENV):
                inherited += (int(environment[FILE_DISPATCH_FD_ENV]),)
            result = subprocess.run(
                [str(wrapper)],
                env=environment | {"MARKETHUB_BACKFILL_LOCK_STATUS_FD": str(status_fd)},
                pass_fds=inherited,
                check=False,
            )
        finally:
            os.close(status_fd)
        lock_status.seek(0)
        status = lock_status.read(128)
        checkpoint = CHECKPOINT_RESPONSE.fullmatch(status)
        return (
            result.returncode,
            result.returncode == 75 and status == LOCK_BUSY_RESPONSE,
            checkpoint[1].decode("ascii") if checkpoint else None,
        )


def _verify_worker_state(
    state_path: Path, start_date: str, end_date: str, worker_run_id: str, expected_sha256: str | None,
    source_package_id: str | None, *, require_money_flow_fact_digests: bool,
) -> tuple[dict[str, str], dict[str, str]]:
    if expected_sha256 is None:
        raise ValueError(f"worker did not confirm its final checkpoint: {state_path}")
    state = read_paired_worker_checkpoint(state_path, worker_run_id, expected_sha256)
    if state.get("source_package_id") != source_package_id:
        raise ValueError(f"worker state source package differs from the batch identity: {state_path}")
    dates = validate_completed_trade_dates(state.get("completed_trade_dates"), start_date, end_date, state_path)
    scope = validate_stock_universes(state.get("completed_stock_universes"), dates)
    fact_digests = state.get("completed_money_flow_fact_digests")
    if require_money_flow_fact_digests:
        fact_digests = validate_money_flow_fact_digests(fact_digests, dates)
    elif fact_digests is not None:
        raise ValueError(f"unexpected money-flow fact digests in worker state: {state_path}")
    return scope, fact_digests or {}


def _preflight_online_sources(environment: dict[str, str]) -> None:
    runtime_root = Path(environment["MARKETHUB_RUNTIME_ROOT"])
    python = environment.get("MARKETHUB_PYTHON") or str(runtime_root / ".venv/bin/python")
    script_root = Path(__file__).resolve().parent
    for stage in STAGES:
        worker = script_root / f"backfill_stock_{stage.name}.py"
        result = subprocess.run([python, str(worker), "--check-source"], env=environment, check=False)
        if result.returncode:
            raise ValueError(f"online source handler unavailable: {stage.name}")


def _run_batch(
    directory_fd: int, path: Path, identity: dict[str, str], environment: dict[str, str]
) -> int:
    progress = _read_receipt(directory_fd, path, identity)
    phase = progress.phase
    funded_scope = progress.funded_scope
    funded_money_flow_fact_digests = progress.funded_money_flow_fact_digests
    if phase == STAGES[-1].success:
        print(f"Batch already complete: {path}", flush=True)
        return 0
    if PHASES[phase] == "intent":
        raise ValueError(f"worker outcome unknown ({phase}); reconcile the batch receipt: {path}")
    if PHASES[phase] == "failure":
        raise ValueError(f"worker failed ({phase}); reconcile the batch receipt: {path}")

    stages = STAGES if phase == PENDING else STAGES[1:]
    for stage in stages:
        state_path = Path(identity[f"{stage.name}_state"])
        if state_path.exists() or state_path.is_symlink():
            print(f"Paired backfill requires a new {stage.name} state file: {state_path}", file=sys.stderr)
            return 64
    if "input_sha256" not in identity:
        _preflight_online_sources(environment)
    for stage in stages:
        wrapper = Path(__file__).resolve().with_name(f"run_stock_{stage.name}_backfill.sh")
        prefix = "MARKETHUB_" + stage.name.upper()
        worker_run_id = uuid4().hex
        worker_environment = environment | {
            prefix + "_START_DATE": identity["start_date"],
            prefix + "_END_DATE": identity["end_date"],
            prefix + "_STATE_PATH": identity[f"{stage.name}_state"],
            "MARKETHUB_BACKFILL_REQUIRE_FRESH_STATE": "1",
            EXPECTED_CHECKPOINT_ENV: "",
            WORKER_RUN_ID_ENV: worker_run_id,
        }
        # Persist intent before dispatch. An interruption requires reconciliation.
        with _open_file_dispatch("input_sha256" in identity) as fd:
            intent_sha256 = _save_receipt(
                directory_fd,
                path,
                identity,
                stage.intent,
                None,
                funded_scope,
                funded_money_flow_fact_digests,
                file_dispatch=(worker_run_id, fd) if fd is not None else None,
            )
            if fd is not None:
                worker_environment[FILE_INTENT_ENV] = str(path)
                worker_environment[FILE_INTENT_SHA256_ENV] = intent_sha256
                worker_environment[FILE_DISPATCH_FD_ENV] = str(fd)
            if stage == STAGES[1]:
                worker_environment[FUNDED_SCOPE_RECEIPT_ENV] = str(path)
                worker_environment[FUNDED_SCOPE_RECEIPT_SHA256_ENV] = intent_sha256
            code, lock_busy, checkpoint_sha256 = _run_worker(wrapper, worker_environment)
        if lock_busy:
            # The wrapper reported contention before dispatching its worker.
            _save_receipt(
                directory_fd,
                path,
                identity,
                phase,
                None if phase == PENDING else 0,
                funded_scope,
                funded_money_flow_fact_digests,
            )
            return code
        if code == 0:
            try:
                scope, fact_digests = _verify_worker_state(
                    Path(identity[f"{stage.name}_state"]), identity["start_date"], identity["end_date"],
                    worker_run_id,
                    checkpoint_sha256,
                    None if "input_sha256" in identity else identity[f"{stage.name}_source_package"],
                    require_money_flow_fact_digests=stage == STAGES[0] and "input_sha256" not in identity,
                )
                if stage == STAGES[0]:
                    funded_scope, funded_money_flow_fact_digests = scope, fact_digests
                elif scope != funded_scope:
                    raise ValueError("market-indicator completion scope differs from the verified money-flow scope")
            except (OSError, ValueError) as exc:
                print(f"Batch worker did not prove completion ({stage.name}): {exc}", file=sys.stderr)
                code = 65
        if code:
            exit_code = 128 - code if code < 0 else code
            _save_receipt(
                directory_fd,
                path,
                identity,
                stage.failure,
                exit_code,
                funded_scope,
                funded_money_flow_fact_digests,
            )
            print(f"Batch worker failed ({stage.name}, exit {exit_code}): {path}", file=sys.stderr)
            return exit_code
        phase = stage.success
        _save_receipt(
            directory_fd,
            path,
            identity,
            phase,
            0,
            funded_scope,
            funded_money_flow_fact_digests,
        )

    print(f"Batch complete: {path}", flush=True)
    return 0


def _inspect_facts(
    cursor, days: dict, trade_date: str, stage: str, markets: dict[str, str], fields: tuple[str, ...],
) -> dict[str, int]:
    from psycopg import sql

    items, source = backfill_file_rows(days, trade_date, stage, markets)
    by_code = require_complete_rows(
        trade_date=trade_date, expected_markets=markets, items=items, required_fields=fields, label=stage,
    )
    expected = {(market, code): by_code[code] for code, market in markets.items()}
    table = f"stock_{stage}_daily"
    cursor.execute("select to_regclass(%s) as relation", (f"fact.{table}",))
    if cursor.fetchone()["relation"] is None:
        rows = []
    else:
        cursor.execute(
            sql.SQL(
                "select market, code, source, {} from {} where trade_date = %s::date and ({})"
            ).format(
                sql.SQL(", ").join(map(sql.Identifier, fields)),
                sql.Identifier("fact", table),
                sql.SQL(ORDINARY_A_SHARE_FILTER),
            ),
            (trade_date,),
        )
        rows = cursor.fetchall()

    stored = {(row["market"], row["code"]): row for row in rows}
    if len(stored) != len(rows):
        raise RuntimeError(f"duplicate stored stock keys: {trade_date} {stage}")
    matching = sum(
        row["source"] == source and all(row[field] == float(expected[key][field]) for field in fields)
        for key, row in stored.items() if key in expected
    )
    missing = len(expected.keys() - stored.keys())
    unexpected = len(stored.keys() - expected.keys())
    return {
        "expected": len(expected), "stored": len(stored), "matching": matching, "missing": missing,
        "unexpected": unexpected, "different_values_or_source": len(expected) - missing - matching,
    }


def _database_options() -> dict[str, str]:
    db_keys = {
        "host": "HOST", "port": "PORT", "dbname": "NAME", "user": "USER", "password": "PASSWORD",
    }
    db = {key: os.getenv(f"MARKETHUB_DB_{suffix}", "") for key, suffix in db_keys.items()}
    if any(not value for value in db.values()):
        raise ValueError("stock backfill requires the configured MarketHub database connection")
    return db


@contextmanager
def _read_only_snapshot():
    import psycopg
    from backfill_stock_money_flow import _bootstrap_env
    from psycopg.rows import dict_row

    _bootstrap_env()
    try:
        with (
            psycopg.connect(**_database_options(), connect_timeout=10, row_factory=dict_row) as connection,
            connection.cursor() as cursor,
        ):
            cursor.execute("set transaction isolation level repeatable read read only")
            cursor.execute("set local statement_timeout = '30s'")
            yield cursor
    except psycopg.Error as exc:
        raise RuntimeError("could not inspect the configured MarketHub database") from exc


def _inspect_batch(directory_fd: int, path: Path, identity: dict[str, str], days: dict) -> int:
    progress = _read_receipt(directory_fd, path, identity, inspecting=True)
    phase, funded_scope = progress.phase, progress.funded_scope
    if phase == PENDING:
        raise ValueError(f"no dispatched batch to inspect: {path}")

    from backfill_stock_market_indicators import (
        REQUIRED_BASIC_FIELDS,
        REQUIRED_MARKET_VALUE_FIELDS,
        REQUIRED_VALUATION_FIELDS,
    )
    from backfill_stock_money_flow import REQUIRED_FIELDS

    results = {}
    matches_database = None
    indicators = REQUIRED_BASIC_FIELDS + REQUIRED_MARKET_VALUE_FIELDS + REQUIRED_VALUATION_FIELDS
    with _read_only_snapshot() as cursor:
        if progress.financial_review is not None:
            from atomic_stock_finance import read_current_finance_review

            try:
                matches_database = read_current_finance_review(cursor) == progress.financial_review
            except RuntimeError:
                matches_database = False
        for trade_date in sorted(days):
            markets = active_stock_universe(trade_date, cursor=cursor)
            results[trade_date] = {
                "matches_receipt_stock_scope": (
                    funded_scope.get(trade_date) == stock_universe_digest(markets)
                    if funded_scope else None
                ),
                "money_flow": _inspect_facts(
                    cursor, days, trade_date, "money_flow", markets, REQUIRED_FIELDS,
                ),
                "market_indicators": _inspect_facts(
                    cursor, days, trade_date, "market_indicators", markets, indicators,
                ),
            }

    # A snapshot match reports current facts and cannot establish which worker wrote them.
    result = {
        "batch_id": identity["batch_id"], "input_sha256": identity["input_sha256"],
        "receipt_phase": phase, "read_only": True, "dates": results,
    }
    if progress.source_approval_sha256 is not None:
        result["source_approval_sha256"] = progress.source_approval_sha256
    if progress.financial_review is not None:
        result["financial_review"] = progress.financial_review
        result["matches_database_financial_review"] = matches_database
    print(json.dumps(result, sort_keys=True))
    return 0


def _check_input_stage(
    cursor, days: dict, day: str, stage: Stage, markets: dict[str, str], reviewed: bool,
) -> None:
    from backfill_stock_market_indicators import (
        _check_reviewed_quote_values,
        prepare_indicator_rows,
    )
    from backfill_stock_money_flow import _check_reviewed_turnover, validate_money_flow_rows

    items, source = backfill_file_rows(days, day, stage.name, markets)
    if stage == STAGES[0]:
        by_code = validate_money_flow_rows(day, markets, items, reviewed=reviewed)
        if reviewed:
            _check_reviewed_turnover(cursor, day, markets, by_code)
    else:
        rows = prepare_indicator_rows(day, markets, items, items, items, source=source)
        if reviewed:
            _check_reviewed_quote_values(cursor, day, rows)

    # The workers create missing fact tables on first use. Never create them here.
    table = f"stock_{stage.name}_daily"
    cursor.execute("select to_regclass(%s) as relation", (f"fact.{table}",))
    if cursor.fetchone()["relation"] is None:
        return
    require_dated_financial_fact_scope(day, table, cursor=cursor)
    if stage == STAGES[0]:
        # Paired funding must end with exactly the active keys, even on unreviewed
        # days. An upsert can supply missing rows but cannot remove extra keys.
        cursor.execute(
            "select market, code from fact.stock_money_flow_daily "
            f"where trade_date = %s::date and ({ORDINARY_A_SHARE_FILTER})",
            (day,),
        )
        stored = cursor.fetchall()
        keys = {(row["market"], row["code"]) for row in stored}
        if len(keys) != len(stored) or not keys <= {(m, c) for c, m in markets.items()}:
            raise RuntimeError(f"资金流事实范围与配对股票池不一致: trade_date={day}")


def _check_input(
    identity: dict[str, str], days: dict, *, approved_roster: str | None = None,
) -> int:
    results = {}
    with _read_only_snapshot() as cursor:
        if approved_roster is not None:
            require_approved_stock_scope(cursor, approved_roster)
        eligible = set(eligible_active_trade_dates(
            identity["start_date"], identity["end_date"], cursor=cursor,
        ))
        valid = eligible == set(days)
        for day in sorted(days):
            cursor.execute(
                "select 1 from audit.stock_daily_recovery_scope where trade_date = %s::date",
                (day,),
            )
            reviewed = cursor.fetchone() is not None
            result: dict[str, object] = {"reviewed": reviewed, "expected": None}
            results[day] = result
            try:
                markets = active_stock_universe(day, cursor=cursor)
            except (ValueError, RuntimeError) as exc:
                valid = False
                for stage in STAGES:
                    result[stage.name] = {
                        "valid": False, "rows": len(days[day][stage.name]["rows"]),
                        "error": str(exc),
                    }
                continue
            result["expected"] = len(markets)
            for stage in STAGES:
                status: dict[str, object] = {
                    "valid": True, "rows": len(days[day][stage.name]["rows"]),
                }
                result[stage.name] = status
                try:
                    _check_input_stage(cursor, days, day, stage, markets, reviewed)
                except (ValueError, RuntimeError, ArithmeticError) as exc:
                    valid = False
                    status.update(valid=False, error=str(exc))

    result = {
        "mode": "check_input", "batch_id": identity["batch_id"],
        "input_sha256": identity["input_sha256"],
        "read_only": True, "valid": valid, "dates": results,
        "missing_dates": sorted(eligible - days.keys()),
        "unexpected_dates": sorted(days.keys() - eligible),
    }
    if approved_roster is not None:
        result["source_approval_sha256"] = identity["source_approval_sha256"]
        result["approved_stock_universe_sha256"] = approved_roster
    print(json.dumps(result, sort_keys=True))
    return 0 if valid else 1


def _with_batch_lock(
    directory_fd: int, path: Path, identity: dict[str, str], environment: dict[str, str], *,
    inspect_days: dict | None = None, approved_days: dict | None = None, approved_roster: str | None = None,
) -> int:
    inspecting = inspect_days is not None
    flags = FILE_READ_FLAGS if inspecting else os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    descriptor = os.open(
        path.with_suffix(".lock").name,
        flags,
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
            mode = fcntl.LOCK_SH if inspecting else fcntl.LOCK_EX
            fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"Batch busy: {identity['batch_id']}", file=sys.stderr)
            return 75
        if inspecting:
            return _inspect_batch(directory_fd, path, identity, inspect_days)
        if approved_days is not None:
            return _run_approved_batch(directory_fd, path, identity, approved_days, approved_roster)
        return _run_batch(directory_fd, path, identity, environment)
    finally:
        os.close(descriptor)



def _run_approved_batch(
    directory_fd: int, path: Path, identity: dict[str, str], days: dict, approved_roster: str | None,
) -> int:
    import psycopg
    from atomic_stock_finance import apply_approved_finance
    from psycopg.rows import dict_row

    progress = _read_receipt(directory_fd, path, identity)
    if progress.receipt_version is not None and progress.receipt_version != ATOMIC_RECEIPT_VERSION:
        raise ValueError(f"legacy financial batch receipt requires read-only reconciliation: {path}")
    if approved_roster is None:
        raise ValueError("approved financial backfill requires its reviewed stock universe")

    lock = Path(identity["maintenance_lock"])
    lock.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("stock-bar maintenance lock must be a regular file")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("stock-bar maintenance writer already active", file=sys.stderr)
            return 75
        try:
            with psycopg.connect(**_database_options(), connect_timeout=10, row_factory=dict_row) as connection:
                with connection.cursor() as cursor:
                    cursor.execute("set local lock_timeout = '10s'")
                    cursor.execute("set local statement_timeout = '60s'")
                    review = apply_approved_finance(
                        cursor, days, batch_identity_sha256=_batch_identity_sha256(identity),
                        source_approval_sha256=identity["source_approval_sha256"],
                        input_sha256=identity["input_sha256"], stock_universe_sha256=approved_roster,
                        expected_receipt=progress.financial_review,
                    )
        except psycopg.Error as exc:
            raise RuntimeError(f"atomic stock financial backfill could not commit: {exc.diag.message_primary}") from exc

        if progress.financial_review is None:
            try:
                _write_receipt(directory_fd, path, {
                    "version": ATOMIC_RECEIPT_VERSION,
                    "identity": identity,
                    "phase": STAGES[-1].success,
                    "exit_code": 0,
                    "money_flow_scope": {APPROVED_DAY: approved_roster},
                    "financial_review": review,
                })
            except OSError as exc:
                raise RuntimeError(
                    f"financial facts are committed; retry the same batch to restore its file receipt: {exc}"
                ) from exc
            print(f"Batch complete: {path}", flush=True)
        else:
            print(f"Batch already complete: {path}", flush=True)
        return 0
    finally:
        os.close(descriptor)


def main() -> int:
    args = _arguments()
    try:
        from backfill_stock_money_flow import _bootstrap_env

        _bootstrap_env()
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
        # Preserve a state symlink so the fresh-file checks can reject it.
        money = _file_path(args.money_flow_state, resolve_leaf=False)
        indicators = _file_path(args.market_indicators_state, resolve_leaf=False)
        if _overlap(lock, directory) or any(
            _overlap(state, directory) or _overlap(state, lock) for state in (money, indicators)
        ) or _overlap(money, indicators):
            raise ValueError("worker state, maintenance lock, and batch receipt paths must be distinct")

        identity = {
            "batch_id": args.batch_id,
            "market_scope": MARKET_SCOPE,
            "start_date": args.start_date,
            "end_date": args.end_date,
            "money_flow_state": str(money),
            "market_indicators_state": str(indicators),
            "maintenance_lock": str(lock),
        }
        environment = dict(os.environ) | {
            "MARKETHUB_RUNTIME_ROOT": str(root),
            "MARKETHUB_STOCK_BAR_MAINTENANCE_LOCK": str(lock),
            FILE_INPUT_ENV: "",
            FILE_INPUT_SHA256_ENV: "",
            FILE_INTENT_ENV: "",
            FILE_INTENT_SHA256_ENV: "",
            FILE_DISPATCH_FD_ENV: "",
            APPROVAL_PATH_ENV: "",
            APPROVAL_PIN_ENV: "",
            APPROVAL_RAW_ENV: "",
        }
        if (args.input_bundle is None) != (args.input_sha256 is None):
            raise ValueError("pass --input-bundle and --input-sha256 together")
        if args.inspect and args.input_bundle is None:
            raise ValueError("--inspect requires a pinned --input-bundle and --input-sha256")
        if args.check_input and args.input_bundle is None:
            raise ValueError("--check-input requires a pinned --input-bundle and --input-sha256")
        approval_inputs = (args.source_approval, args.source_approval_sha256, args.source_raw_directory)
        has_approval = any(value is not None for value in approval_inputs)
        if args.inspect and has_approval:
            raise ValueError("--inspect reads the existing batch receipt without source approval options")
        if has_approval and not all(value is not None for value in approval_inputs):
            raise ValueError("pass --source-approval, --source-approval-sha256 and --source-raw-directory together")
        writing = not (args.check_input or args.inspect)
        exact_target = args.start_date == APPROVED_DAY and args.end_date == APPROVED_DAY
        if writing and includes_approved_day(args.start_date, args.end_date) and (
            not exact_target or args.input_bundle is None or not has_approval
        ):
            raise ValueError(f"{APPROVED_DAY} stock financial writes require a one-day bundle and independent source approval")
        if has_approval and (not exact_target or args.input_bundle is None):
            raise ValueError(f"stock financial source approval applies only to a pinned {APPROVED_DAY} one-day bundle")
        days = None
        approved_roster = None
        if args.input_bundle is not None:
            input_path = _file_path(args.input_bundle, resolve_leaf=False)
            if any(_overlap(input_path, path) for path in (directory, lock, money, indicators)):
                raise ValueError("stock backfill input must be distinct from the lock, receipt and worker state")
            days = read_backfill_file(input_path, args.input_sha256, args.start_date, args.end_date)
            identity["input_sha256"] = args.input_sha256
            if has_approval:
                approval_path = _file_path(args.source_approval, resolve_leaf=False)
                raw_directory = Path(args.source_raw_directory)
                if raw_directory.is_absolute():
                    raw_directory = raw_directory.parent.resolve() / raw_directory.name
                if any(_overlap(evidence, path) for evidence in (approval_path, raw_directory)
                       for path in (directory, lock, money, indicators)):
                    raise ValueError("stock backfill source evidence must be distinct from the lock, receipt and worker state")
                approved_roster = review_source_approval(
                    approval_path, args.source_approval_sha256, raw_directory, args.input_sha256, days,
                )
                identity["source_approval_sha256"] = args.source_approval_sha256
            if args.check_input:
                return _check_input(identity, days, approved_roster=approved_roster)
            environment[FILE_INPUT_ENV] = str(input_path)
            environment[FILE_INPUT_SHA256_ENV] = args.input_sha256
        else:
            for stage in STAGES:
                env_key = f"MARKETHUB_{stage.name.upper()}_SOURCE_PACKAGE"
                identity[f"{stage.name}_source_package"] = require_non_tushare_source_package(
                    environment.get(env_key, ""),
                )
            environment.update({
                f"MARKETHUB_{stage.name.upper()}_SOURCE_PACKAGE":
                    identity[f"{stage.name}_source_package"]
                for stage in STAGES
            })
        with _receipt_directory(root, create=not args.inspect) as directory_fd:
            path = directory / f"{args.batch_id}.json"
            return _with_batch_lock(
                directory_fd, path, identity, environment,
                inspect_days=days if args.inspect else None,
                approved_days=days if approved_roster is not None else None,
                approved_roster=approved_roster,
            )
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Stock backfill batch: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
