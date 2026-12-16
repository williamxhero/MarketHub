"""Materialize missing stock 30m days from complete real 1m facts only.

This explicit derived maintenance path never replaces an existing 30m day.
Every source code-day must have all 240 standard minutes and non-null amount.
"""

from __future__ import annotations

import argparse
import atexit
import csv
import fcntl
import gzip
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen

import psycopg

from quotemux.stock_scope import dated_bar_stock_condition, stock_market_condition


# Share the installed reader's canonical market/code predicate across every
# maintenance phase. Keep date predicates outside this inlinable subquery.
COMPLETE_SOURCE = f"""(
    select coverage.market, coverage.code, coverage.trade_date
    from readmodel.stock_bar_1m_daily_coverage coverage
    where coverage.row_count = 240 and {dated_bar_stock_condition("coverage", "coverage.trade_date")}
)"""


# Keep the established floor-to-half-hour convention, including the
# single-minute buckets at the end of each session.
BUCKET_TIMES = """(time '09:30', time '10:00', time '10:30', time '11:00', time '11:30',
                   time '13:00', time '13:30', time '14:00', time '14:30', time '15:00')"""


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
    handle = lock_path.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return False
    atexit.register(handle.close)
    return True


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


def query_api(base_url: str, path: str) -> object:
    with urlopen(f"{base_url}{path}", timeout=15) as response:
        return json.load(response)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def candidate_days(connection: psycopg.Connection, minimum_codes: int, max_days: int) -> list[tuple[str, int]]:
    with connection.cursor() as cursor:
        cursor.execute("set local statement_timeout = '120s'")
        cursor.execute(
            f"""
            with target as (
                select bar_time::date as trade_date, market, code,
                       count(*) as row_count,
                       count(*) filter (where amount is null or bar_time::time not in {BUCKET_TIMES}) as invalid_bars,
                       count(distinct bar_time) as unique_bars
                from fact.stock_bar_30m existing
                where {stock_market_condition("existing")}
                  and bar_time >= current_date - interval '180 days'
                group by 1, 2, 3
            ), incomplete_days as (
                select source.trade_date, count(*)::int as code_count,
                       count(*) filter (
                           where coalesce(target.row_count, 0) <> 10
                              or target.invalid_bars > 0 or target.unique_bars <> 10
                       ) as incomplete_codes
                from {COMPLETE_SOURCE} source
                left join target on target.trade_date = source.trade_date
                                and target.market = source.market
                                and target.code = source.code
                where source.trade_date >= current_date - interval '180 days'
                group by source.trade_date
            )
            select trade_date::text, code_count
            from incomplete_days
            where code_count >= %s and incomplete_codes > 0
            order by trade_date desc
            limit %s
            """,
            (minimum_codes, max_days),
        )
        return [(str(day), int(count)) for day, count in cursor.fetchall()]


def source_keys_and_integrity(connection: psycopg.Connection, trade_date: str, expected_codes: int) -> list[tuple[str, str]]:
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            select market, btrim(code)
            from {COMPLETE_SOURCE} source
            where trade_date = %s::date
            order by market, code
            """,
            (trade_date,),
        )
        keys = [(str(market), str(code)) for market, code in cursor.fetchall()]
        if len(keys) != expected_codes or len(set(keys)) != expected_codes:
            raise RuntimeError(f"{trade_date}: source code count changed")
        cursor.execute(
            f"""
            select count(*),
                   count(*) filter (where bars.amount is null),
                   count(*) filter (where bars.bar_time <> date_trunc('minute', bars.bar_time) or not (
                       bars.bar_time::time between time '09:31:00' and time '11:30:00'
                       or bars.bar_time::time between time '13:01:00' and time '15:00:00'
                   ))
            from fact.stock_bar_1m bars
            join {COMPLETE_SOURCE} complete
              on complete.market = bars.market
             and complete.code = bars.code
             and complete.trade_date = %s::date
            where bars.bar_time >= %s::date
              and bars.bar_time < %s::date + interval '1 day'
            """,
            (trade_date, trade_date, trade_date),
        )
        rows, null_amount, unexpected_time = cursor.fetchone()
    if (rows, null_amount, unexpected_time) != (expected_codes * 240, 0, 0):
        raise RuntimeError(
            f"{trade_date}: source integrity failed rows={rows} null_amount={null_amount} unexpected_time={unexpected_time}"
        )
    return keys


def materialize(
    connection: psycopg.Connection, trade_date: str, expected_codes: int, expected_keys: list[tuple[str, str]]
) -> tuple[int, int]:
    with connection.transaction():
        with connection.cursor() as cursor:
            cursor.execute("set local statement_timeout = '180s'")
            cursor.execute("set local timescaledb.max_tuples_decompressed_per_dml_transaction = 0")
            cursor.execute(
                f"""
                create temporary table complete_codes on commit drop as
                select market, code
                from {COMPLETE_SOURCE} source
                where trade_date = %s::date
                """,
                (trade_date,),
            )
            cursor.execute("select market, btrim(code) from complete_codes")
            staged_keys = cursor.fetchall()
            if (len(staged_keys) != expected_codes or len(expected_keys) != expected_codes
                    or len(set(staged_keys)) != expected_codes or set(staged_keys) != set(expected_keys)):
                raise RuntimeError(f"{trade_date}: source keys changed during staging")
            cursor.execute("analyze complete_codes")
            cursor.execute(
                """
                create temporary table staged_30m on commit drop as
                with source_rows as (
                    select bars.market, bars.code, bars.bar_time, bars.open,
                           bars.high, bars.low, bars.close, bars.volume, bars.amount,
                           date_trunc('hour', bars.bar_time)
                             + floor(extract(minute from bars.bar_time) / 30) * interval '30 minutes' as bucket_time
                    from fact.stock_bar_1m bars
                    join complete_codes complete
                      on complete.market = bars.market and complete.code = bars.code
                    where bars.bar_time >= %s::date
                      and bars.bar_time < %s::date + interval '1 day'
                )
                select market, code, bucket_time as bar_time,
                       (array_agg(open order by bar_time))[1] as open,
                       max(high) as high, min(low) as low,
                       (array_agg(close order by bar_time desc))[1] as close,
                       sum(volume)::bigint as volume, sum(amount) as amount,
                       count(amount) as priced_minutes,
                       count(distinct bar_time) filter (
                           where bar_time = date_trunc('minute', bar_time)
                             and (bar_time::time between time '09:31' and time '11:30'
                               or bar_time::time between time '13:01' and time '15:00')
                       ) as unique_minutes,
                       count(*) as source_rows
                from source_rows
                group by market, code, bucket_time
                """,
                (trade_date, trade_date),
            )
            cursor.execute(
                """
                select count(*), sum(buckets),
                       count(*) filter (where buckets <> 10 or priced <> 240 or minutes <> 240 or rows_seen <> 240)
                from (
                    select market, code, count(*) as buckets, sum(priced_minutes) as priced,
                           sum(unique_minutes) as minutes, sum(source_rows) as rows_seen
                    from staged_30m
                    group by market, code
                ) as per_code
                """
            )
            codes, rows, invalid = cursor.fetchone()
            if (codes, rows, invalid) != (expected_codes, expected_codes * 10, 0):
                raise RuntimeError(f"{trade_date}: staged 30m integrity failed rows={rows} codes={codes} invalid={invalid}")
            cursor.execute(
                """
                insert into fact.stock_bar_30m
                    (market, code, bar_time, open, high, low, close, volume, amount)
                select market, code, bar_time, open, high, low, close, volume, amount
                from staged_30m
                on conflict (market, code, bar_time) do nothing
                """
            )
            inserted = cursor.rowcount
            cursor.execute(
                """
                update fact.stock_bar_30m target set amount = staged.amount
                from staged_30m staged
                where target.market = staged.market and target.code = staged.code
                  and target.bar_time = staged.bar_time and target.amount is null
                  and target.bar_time >= %s::date
                  and target.bar_time < %s::date + interval '1 day'
                """,
                (trade_date, trade_date),
            )
            filled_amount = cursor.rowcount
        verify_target(connection, trade_date, expected_codes, expected_keys)
    return inserted, filled_amount


def verify_target(
    connection: psycopg.Connection, trade_date: str, expected_codes: int,
    expected_keys: list[tuple[str, str]] | None = None,
) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            with per_code as (
                select target.market, target.code, count(*) as bars,
                       count(distinct target.bar_time) as unique_bars,
                       count(*) filter (
                           where target.amount is null or target.bar_time::time not in {BUCKET_TIMES}
                       ) as invalid_bars
                from fact.stock_bar_30m target
                join {COMPLETE_SOURCE} source
                  on source.market = target.market and source.code = target.code
                 and source.trade_date = %s::date
                where target.bar_time >= %s::date and target.bar_time < %s::date + interval '1 day'
                group by target.market, target.code
            )
            select market, btrim(code), bars, unique_bars, invalid_bars
            from per_code
            """,
            (trade_date, trade_date, trade_date),
        )
        rows = cursor.fetchall()
    actual_keys = {(market, code) for market, code, *_ in rows}
    if (len(rows) != expected_codes or len(actual_keys) != expected_codes
            or (expected_keys is not None and actual_keys != set(expected_keys))
            or any((bars, unique, missing) != (10, 10, 0) for _, _, bars, unique, missing in rows)):
        raise RuntimeError(f"{trade_date}: persisted 30m verification failed codes={len(rows)} expected={expected_codes}")


def process_day(
    connection: psycopg.Connection, audit_dir: Path, health: dict, trade_date: str, expected_codes: int
) -> None:
    day_dir = audit_dir / trade_date / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    day_dir.mkdir(parents=True)
    try:
        keys = source_keys_and_integrity(connection, trade_date, expected_codes)
        keys_path = day_dir / "source-complete-1m-code-days.csv.gz"
        with gzip.open(keys_path, "wt", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(("market", "code", "trade_date", "bars"))
            writer.writerows((market, code, trade_date, 240) for market, code in keys)
        manifest = {
            "remediation": "explicit_30m_materialization_from_complete_real_1m",
            "trade_date": trade_date,
            "source": "fact.stock_bar_1m",
            "stock_scope": "shsz_ordinary_a_v2",
            "source_complete_code_days": expected_codes,
            "source_rows": expected_codes * 240,
            "source_keys_sha256": sha256(keys_path),
            "script_sha256": sha256(Path(__file__)),
            "expected_target_rows": expected_codes * 10,
            "release": health.get("version"),
            "data_version_before": health.get("data_version"),
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        manifest_path = day_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        # Read-only probes start a transaction; release it before staging temp tables.
        connection.commit()
        inserted, filled_amount = materialize(connection, trade_date, expected_codes, keys)
        verify_target(connection, trade_date, expected_codes, keys)
        connection.commit()
        manifest["inserted_rows"] = inserted
        manifest["filled_null_amount_rows"] = filled_amount
        manifest["finished_at"] = datetime.now(timezone.utc).isoformat()
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"trade_date": trade_date, "complete_codes": expected_codes,
                          "inserted_rows": inserted, "filled_null_amount_rows": filled_amount}), flush=True)
    except Exception as exc:
        connection.rollback()
        failure = {"trade_date": trade_date, "source_complete_code_days": expected_codes,
                   "error": f"{type(exc).__name__}: {exc}",
                   "failed_at": datetime.now(timezone.utc).isoformat()}
        (day_dir / "failure.json").write_text(json.dumps(failure, indent=2) + "\n", encoding="utf-8")
        raise


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--audit-dir", type=Path)
    parser.add_argument("--api-url", default="http://127.0.0.1:8803")
    parser.add_argument("--task-url", default="http://127.0.0.1:8810")
    parser.add_argument("--minimum-codes", type=int, default=1)
    parser.add_argument("--max-days", type=int, default=3)
    args = parser.parse_args()
    if args.minimum_codes < 1 or not 1 <= args.max_days <= 10:
        parser.error("minimum-codes must be >=1 and max-days must be 1..10")
    if args.audit_dir is None:
        args.audit_dir = maintenance_runtime_root() / "audit/stock-30m-from-complete-1m"
    if not acquire_maintenance_lock():
        print("deferred: stock-bar maintenance is already running", file=sys.stderr)
        return 75
    args.audit_dir.mkdir(parents=True, exist_ok=True)
    tasks = query_api(args.task_url, "/api/tasks")
    if not isinstance(tasks, list) or any(
        item.get("group_name") == "MARKETHUB" and item.get("status") == "running"
        for item in tasks
    ):
        print("deferred: MARKETHUB task running; 30m repair remains pending", file=sys.stderr)
        return 75
    health = query_api(args.api_url, "/api/health")
    if not isinstance(health, dict) or health.get("status") != "ok":
        raise RuntimeError("MarketHub health is not ok")
    with db_connection() as connection:
        candidates = candidate_days(connection, args.minimum_codes, args.max_days)
        failures: list[str] = []
        for trade_date, expected_codes in candidates:
            current_health = query_api(args.api_url, "/api/health")
            if not isinstance(current_health, dict) or current_health.get("version") != health.get("version"):
                raise RuntimeError("MarketHub release changed during 30m materialization")
            current_tasks = query_api(args.task_url, "/api/tasks")
            if not isinstance(current_tasks, list) or any(
                item.get("group_name") == "MARKETHUB" and item.get("status") == "running"
                for item in current_tasks
            ):
                print("deferred: MARKETHUB task began during 30m repair", file=sys.stderr)
                return 75
            try:
                process_day(connection, args.audit_dir, current_health, trade_date, expected_codes)
            except Exception as exc:
                failures.append(trade_date)
                print(f"stock 30m day failed: {trade_date}: {type(exc).__name__}: {exc}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"stock 30m materialization failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise
