"""Bounded, resumable repair of audited stock 1m capture gaps on yosef-server.

The scheduler runs this outside daily capture windows. A repair is counted as
successful only when the API reports every requested 240-bar day as covered.
The original gap rows and provider evidence remain in PostgreSQL.
"""

from __future__ import annotations

import argparse
import atexit
import fcntl
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

import psycopg
from quotemux.stock_scope import intraday_daily_eligible, stock_in_scope, stock_market_condition


CAPABILITY = "stocks.quotes.intraday"
DATASET = "stock_bar_1m"
RETRYABLE_GAPS = {"pending", "retrying", "provider_empty", "system_failed"}
REPAIR_MARKETS = ("SHSE", "SZSE")


def maintenance_runtime_root() -> Path:
    """Return the explicit runtime root used by all maintenance state."""
    configured = os.getenv("MARKETHUB_RUNTIME_ROOT", "").strip()
    path = Path(configured)
    if not configured or not path.is_absolute() or configured.endswith("/"):
        raise RuntimeError("MARKETHUB_RUNTIME_ROOT must be an explicit absolute directory")
    return path


def maintenance_lock_path() -> Path:
    """Resolve the shared stock-bar writer lock without a deployment default."""
    runtime_root = maintenance_runtime_root()
    configured = os.getenv("MARKETHUB_STOCK_BAR_MAINTENANCE_LOCK", "").strip()
    path = Path(configured) if configured else runtime_root / "audit/stock-bar-maintenance.lock"
    if not path.is_absolute() or configured.endswith("/"):
        raise RuntimeError("MARKETHUB_STOCK_BAR_MAINTENANCE_LOCK must be an absolute file path")
    return path


def acquire_maintenance_lock() -> bool:
    lock_path = maintenance_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        locked = os.fstat(handle.fileno())
        if locked.st_nlink != 1 or not os.path.samestat(locked, lock_path.lstat()):
            raise RuntimeError("unsafe stock-bar maintenance lock")
    except BlockingIOError:
        handle.close()
        return False
    atexit.register(handle.close)
    return True


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _invalid_number(value: str) -> None:
    raise ValueError(f"invalid JSON number: {value}")


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate field: {key}")
        result[key] = value
    return result


def request_json(base_url: str, path: str, *, payload: dict | None = None) -> object:
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = Request(
        f"{base_url}{path}",
        data=body,
        method="POST" if body is not None else "GET",
        headers={"Content-Type": "application/json"} if body is not None else {},
    )
    with build_opener(_NoRedirect()).open(request, timeout=300 if body is not None else 20) as response:
        if response.status != 200 or response.geturl() != request.full_url:
            raise RuntimeError("unexpected maintenance response")
        return json.load(response, object_pairs_hook=_unique_fields, parse_constant=_invalid_number)


def save_state(path: Path, state: dict) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            json.dump(state, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def record_event(path: Path, event: dict) -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def task_center_busy(task_url: str) -> bool:
    tasks = request_json(task_url, "/api/tasks")
    if not isinstance(tasks, list):
        raise RuntimeError("Task Center returned a non-list task inventory")
    return any(
        item.get("group_name") == "MARKETHUB"
        and item.get("status") == "running"
        and not item.get("is_deleted", False)
        for item in tasks
    )


def capture_busy(api_url: str) -> bool:
    runs = request_json(api_url, "/api/admin/capture-runs?status=running&limit=500")
    if not isinstance(runs, list):
        raise RuntimeError("MarketHub returned a non-list capture run inventory")
    return any(item.get("capability_id") == CAPABILITY for item in runs)


def db_connection() -> psycopg.Connection:
    values = {
        "host": os.getenv("MARKETHUB_DB_HOST") or os.getenv("QUOTEMUX_CACHE_DB_HOST"),
        "port": os.getenv("MARKETHUB_DB_PORT") or os.getenv("QUOTEMUX_CACHE_DB_PORT"),
        "dbname": os.getenv("MARKETHUB_DB_NAME") or os.getenv("QUOTEMUX_CACHE_DB_NAME"),
        "user": os.getenv("MARKETHUB_DB_USER") or os.getenv("QUOTEMUX_CACHE_DB_USER"),
        "password": os.getenv("MARKETHUB_DB_PASSWORD") or os.getenv("QUOTEMUX_CACHE_DB_PASSWORD"),
    }
    if any(not value for value in values.values()):
        raise RuntimeError("production database configuration is incomplete")
    return psycopg.connect(**values, connect_timeout=15)


def unresolved_gaps() -> list[dict]:
    """Read the full Shanghai and Shenzhen queue instead of the API's 5000-row page."""
    with db_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("set transaction read only")
            cursor.execute(
                f"""select market, btrim(code), trade_date::text, status
                   from market_data_capture_gaps gap
                   where capability_id = %s and status not in ('resolved', 'ineligible_suspended')
                     and {stock_market_condition('gap')}
                     and exists (
                         select 1 from fact.stock_daily_1d daily
                         where daily.market = gap.market and daily.code = gap.code
                           and daily.trade_date = gap.trade_date
                           and {intraday_daily_eligible('daily')}
                     )
                   order by trade_date desc, market, code""",
                (CAPABILITY,),
            )
            return [
                {"market": market, "code": code, "trade_date": trade_date, "status": status}
                for market, code, trade_date, status in cursor.fetchall()
                if _repair_stock(code, market)
            ]


def batch_statuses(trade_date: str, codes: list[str]) -> dict[str, str]:
    with db_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("set transaction read only")
            cursor.execute(
                f"""select market, btrim(code), status
                   from market_data_capture_gaps gap
                   where capability_id = %s and trade_date = %s::date
                     and code = any(%s) and {stock_market_condition('gap')}""",
                (CAPABILITY, trade_date, codes),
            )
            return {
                f"{trade_date}|{market}|{code}": status
                for market, code, status in cursor.fetchall()
                if _repair_stock(code, market)
            }


def _repair_stock(code: object, market: object) -> bool:
    return market in REPAIR_MARKETS and stock_in_scope(code, market)


def gap_key(gap: dict) -> str:
    return f"{gap['trade_date']}|{gap['market']}|{gap['code']}"


def select_batch(gaps: list[dict], run_attempts: dict[str, int], size: int) -> list[dict]:
    """Select a bounded retry batch without permanently blacklisting a key.

    The durable attempt counter is audit telemetry.  Using it as an eligibility
    gate made a provider outage permanent: after two failures a key was never
    retried by a later timer run, even after the provider recovered.  The only
    retry limit here is per invocation; the next scheduled run starts a fresh
    retry budget and retains all failure evidence.
    """
    eligible = [
        gap for gap in gaps
        if _repair_stock(gap.get("code"), gap.get("market")) and gap.get("status") in RETRYABLE_GAPS
        and run_attempts.get(gap_key(gap), 0) < 2
    ]
    if not eligible:
        return []
    target_date = str(eligible[0]["trade_date"])
    return [gap for gap in eligible if str(gap["trade_date"]) == target_date][:size]


def validate_batch(batch: dict, *, historical: bool = False) -> None:
    # Historical identities are retained verbatim even when their market is now excluded.
    day, codes, markets = batch["trade_date"], batch["codes"], batch["markets"]
    if (
        datetime.strptime(day, "%Y-%m-%d").date().isoformat() != day
        or not isinstance(codes, list) or not 1 <= len(codes) <= 120
        or len(set(codes)) != len(codes)
        or not all(isinstance(c, str) and len(c) == 6 and c.isascii() and c.isdigit() for c in codes)
        or not isinstance(markets, list) or len(markets) != len(codes)
        or any(m not in (*REPAIR_MARKETS, "BJSE") for m in markets)
        or batch["keys"] != [f"{day}|{m}|{c}" for m, c in zip(markets, codes)]
        or (not historical and any(not _repair_stock(c, m) for m, c in zip(markets, codes)))
    ):
        raise ValueError("invalid stock minute repair batch identity")


def reconcile_pending(state_path: Path, events_path: Path, state: dict) -> bool:
    pending = state["unconfirmed_batch"]
    validate_batch(pending, historical=True)
    in_scope: list[tuple[str, str]] = []
    excluded: list[str] = []
    for code, market, key in zip(pending["codes"], pending["markets"], pending["keys"]):
        if _repair_stock(code, market):
            in_scope.append((code, key))
        else:
            excluded.append(key)

    if in_scope:
        statuses = batch_statuses(pending["trade_date"], [code for code, _ in in_scope])
        if any(statuses.get(key) != "resolved" for _, key in in_scope):
            return False
    if excluded:
        record_event(events_path, {
            "status": "reconciled_in_scope" if in_scope else "excluded_from_repair_scope",
            "prior_batch": pending,
            "reconciled_keys": [key for _, key in in_scope],
            "excluded_keys": excluded,
            "verified_by_result": False,
        })
    else:
        record_event(events_path, {**pending, "status": "reconciled_by_gap_readback", "verified_by_result": False})
    del state["unconfirmed_batch"]
    save_state(state_path, state)
    return True


def validate_receipt(result: dict, scope: dict) -> None:
    task_id = result.get("repair_task_id")
    if (
        type(task_id) is not int or not 0 < task_id < 2**63
        or type(result.get("id")) is not int or result["id"] != task_id
        or result.get("capability_id") != CAPABILITY or result.get("dataset_id") != DATASET
        or result.get("dataset_version") != ""
    ):
        raise ValueError("invalid repair task identity")
    detail = result["detail_json"]
    if not isinstance(detail, dict) or "is_base_exception" in detail:
        raise ValueError("repair terminated without a confirmed result")
    status = result["status"]
    expected = 240 * len(scope["codes"])
    rows, coverage = result["row_count"], result["coverage_count"]
    if type(rows) is not int or type(coverage) is not int or not 0 <= coverage <= rows <= expected or coverage % 240:
        raise ValueError("invalid minute repair counts")
    canonical = {**scope, "codes": sorted(scope["codes"])}
    # QuoteMux pre-execution skips return only a top-level fingerprint. All
    # dispatched runs retain their canonical scope and fingerprint in detail.
    identity = {"dataset": CAPABILITY, "dataset_version": "", "scope": canonical, "write_receipt": "stock_1m_code_day_v1"}
    fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if result.get("repair_fingerprint", fingerprint) != fingerprint:
        raise ValueError("repair fingerprint mismatch")
    if status == "skipped" and rows == 0 and detail.get("reason") in {
        "cache_policy_disabled", "repair_path_unavailable", "empty_window", "empty_batch_size",
    }:
        if "repair_fingerprint" not in result or set(detail) != {"reason"}:
            raise ValueError("invalid repair skip evidence")
        return
    if (
        detail.get("mode") != "repair" or detail.get("repair_dataset") != CAPABILITY
        or detail.get("repair_scope") != canonical or detail.get("repair_dataset_version") != ""
        or detail.get("repair_fingerprint") != fingerprint
    ):
        raise ValueError("repair response does not match the requested scope")
    if status == "skipped" and rows == 0 and detail.get("reason") == "advisory_lock_busy":
        if "failed_batches" in detail or "partial_batches" in detail:
            raise ValueError("inconsistent busy response")
        return
    failures, partial = detail["failed_batches"], detail["partial_batches"]
    if not isinstance(failures, list) or not isinstance(partial, list):
        raise ValueError("invalid repair batch evidence")
    for issue in failures + partial:
        if "xid" in issue or "code" in issue:
            raise RuntimeError(f"repair commit unconfirmed: code={issue.get('code')} xid={issue.get('xid')}")
        if (
            issue.get("request_identity") not in (canonical, {})
            or not isinstance(issue.get("error"), str) or not issue["error"]
        ):
            raise ValueError("invalid repair issue identity")
    if status == "success" and not failures and not partial and coverage == expected:
        return
    if status == "partial" and not failures and partial:
        return
    if status == "failed" and failures:
        return
    raise ValueError("inconsistent or nonterminal minute repair result")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api-url", default="http://127.0.0.1:8803")
    parser.add_argument("--task-url", default="http://127.0.0.1:8810")
    parser.add_argument("--audit-dir", type=Path)
    parser.add_argument("--batch-size", type=int, default=50)
    parser.add_argument("--max-batches", type=int, default=500)
    parser.add_argument("--stop-at-utc", default="15:40")
    args = parser.parse_args()
    if not 1 <= args.batch_size <= 120 or not 1 <= args.max_batches <= 10000:
        parser.error("batch-size must be 1..120 and max-batches 1..10000")
    if args.audit_dir is None:
        args.audit_dir = maintenance_runtime_root() / "audit/stock-intraday-gap-backfill"
    state_path = args.audit_dir / "state.json"
    events_path = args.audit_dir / "events.jsonl"
    if os.getenv("MARKETHUB_RUNTIME_ROOT") and maintenance_lock_path().resolve() in {
        state_path.resolve(), events_path.resolve(),
    }:
        raise RuntimeError("maintenance lock aliases the repair audit")
    if not acquire_maintenance_lock():
        print("deferred: stock-bar maintenance is already running", file=sys.stderr)
        return 75
    stop_time = time.fromisoformat(args.stop_at_utc)
    stop_at = datetime.combine(datetime.now(timezone.utc).date(), stop_time, timezone.utc)
    args.audit_dir.mkdir(parents=True, exist_ok=True)
    if state_path.is_symlink() or events_path.is_symlink():
        raise RuntimeError("unsafe repair audit path")
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields, parse_constant=_invalid_number)
    except FileNotFoundError:
        state = {"started_at": datetime.now(timezone.utc).isoformat(), "attempts": {}, "total_batches": 0}
    if "unconfirmed_batch" in state and not reconcile_pending(state_path, events_path, state):
        print("deferred: prior stock minute repair remains unconfirmed; reconcile before resubmitting", file=sys.stderr)
        return 2
    attempts = state.setdefault("attempts", {})  # lifetime audit, not a permanent retry ban
    run_attempts: dict[str, int] = {}
    start_health = request_json(args.api_url, "/api/health")
    if not isinstance(start_health, dict) or start_health.get("status") != "ok":
        raise RuntimeError("MarketHub health is not ok")
    release = start_health.get("version")
    if not isinstance(release, str) or not release.strip():
        raise RuntimeError("MarketHub release identity is absent")
    state["release"] = release
    state["last_started_at"] = datetime.now(timezone.utc).isoformat()
    gaps = unresolved_gaps()
    state["unresolved_at_start"] = len(gaps)
    save_state(state_path, state)

    for batch_index in range(args.max_batches):
        # A request can consume its full 300-second bound. Stop before entering
        # the next scheduled global-update window, never in the middle of it.
        if datetime.now(timezone.utc) + timedelta(seconds=330) >= stop_at:
            state["last_stop_reason"] = "time_window"
            break
        current_health = request_json(args.api_url, "/api/health")
        if not isinstance(current_health, dict) or current_health.get("status") != "ok" or current_health.get("version") != release:
            raise RuntimeError("MarketHub release changed during historical backfill")
        if task_center_busy(args.task_url) or capture_busy(args.api_url):
            state["last_stop_reason"] = "daily_capture_or_task_running"
            break
        # The daily observation or suspension may have changed during the
        # previous request. Recheck before every retry or new dispatch.
        if batch_index > 0:
            gaps = unresolved_gaps()
        batch = select_batch(gaps, run_attempts, args.batch_size)
        if not batch:
            state["last_stop_reason"] = "all_resolved" if not gaps else "per_run_retry_limit"
            break
        trade_date = str(batch[0]["trade_date"])
        codes = [str(gap["code"]) for gap in batch]
        keys = [gap_key(gap) for gap in batch]
        event = {
            "started_at": datetime.now(timezone.utc).isoformat(),
            "release": release,
            "data_version_before": current_health.get("data_version"),
            "trade_date": trade_date,
            "codes": codes,
            "markets": [str(gap["market"]) for gap in batch],
        }
        scope = {
            "codes": codes, "freq": "1m", "adjust": "none",
            "start_time": f"{trade_date} 09:31:00",
            "end_time": f"{trade_date} 15:00:00",
        }
        # Persist ownership before the side effect. An interrupted caller can
        # only relinquish this batch after independent readback of every key.
        state["unconfirmed_batch"] = {**event, "keys": keys}
        validate_batch(state["unconfirmed_batch"])
        save_state(state_path, state)
        try:
            result = request_json(args.api_url, "/api/admin/data-repairs", payload={"dataset_id": DATASET, "scope": scope})
            if not isinstance(result, dict):
                raise RuntimeError("MarketHub returned a non-object repair result")
            event["repair_task_id"] = result.get("repair_task_id")
            validate_receipt(result, scope)
            expected = 240 * len(batch)
            event.update({
                "status": result.get("status"),
                "row_count": result.get("row_count"),
                "coverage_count": result.get("coverage_count"),
                "expected_count": expected,
                "error_message": result.get("error_message", ""),
            })
            event["verified_by_result"] = (
                result.get("status") == "success"
                and result.get("row_count") == expected
                and result.get("coverage_count") == expected
            )
            statuses = batch_statuses(trade_date, codes)
            resolved = {key for key in keys if statuses.get(key) == "resolved"}
            suspended = {key for key in keys if statuses.get(key) == "ineligible_suspended"}
            retryable = {key for key in keys if statuses.get(key) in RETRYABLE_GAPS}
            if len(resolved | suspended | retryable) != len(keys) or result["coverage_count"] > 240 * len(resolved):
                raise RuntimeError("gap readback does not confirm minute repair coverage")
            event["resolved_code_days"] = len(resolved)
            event["verified_by_result"] = event["verified_by_result"] and len(resolved) == len(keys)
            finished = resolved | suspended
            gaps = [gap for gap in gaps if gap_key(gap) not in finished]
            for key in retryable:
                run_attempts[key] = run_attempts.get(key, 0) + 1
                attempts[key] = attempts.get(key, 0) + 1
            del state["unconfirmed_batch"]
        except Exception as exc:
            event.update({"status": "exception", "error": f"{type(exc).__name__}: {exc}"[:1000], "verified_by_result": False})
            state["unconfirmed_batch"].update(event)
            state["last_stop_reason"] = "unconfirmed_batch"
        state["total_batches"] = int(state.get("total_batches", 0)) + 1
        state["last_event"] = {key: event[key] for key in ("started_at", "trade_date", "status", "verified_by_result")}
        state["updated_at"] = datetime.now(timezone.utc).isoformat()
        record_event(events_path, event)
        save_state(state_path, state)
        if "unconfirmed_batch" in state:
            break
    else:
        state["last_stop_reason"] = "max_batches"
    state["last_finished_at"] = datetime.now(timezone.utc).isoformat()
    state["unresolved_after"] = len(unresolved_gaps())
    save_state(state_path, state)
    print(json.dumps({
        "release": release,
        "total_batches": state["total_batches"],
        "last_stop_reason": state["last_stop_reason"],
        "unresolved_at_start": state["unresolved_at_start"],
        "unresolved_after": state["unresolved_after"],
        "last_event": state.get("last_event"),
    }))
    return 0 if state["unresolved_after"] == 0 and "unconfirmed_batch" not in state else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"stock intraday backfill failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise
