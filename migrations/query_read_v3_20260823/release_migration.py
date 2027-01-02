from __future__ import annotations

import argparse
from datetime import date
import json
import os
from pathlib import Path
import socket
from typing import Any

import psycopg
from psycopg.rows import dict_row

from services.daily_coverage_read_model import build_current_stock_daily_coverage
from services.dataset_versions import dataset_version_from_state
from services.minute_coverage_read_model import build_stock_1m_daily_coverage, inspect_stock_1m_daily_coverage


MIGRATION_ID = "markethub-query-read-v3-20260823"


def _connect() -> psycopg.Connection[Any]:
    return psycopg.connect(
        host=os.environ["MARKETHUB_DB_HOST"], port=int(os.environ["MARKETHUB_DB_PORT"]),
        dbname=os.environ["MARKETHUB_DB_NAME"], user=os.environ["MARKETHUB_DB_USER"],
        password=os.environ["MARKETHUB_DB_PASSWORD"], connect_timeout=10, row_factory=dict_row,
        application_name=MIGRATION_ID,
    )


def preflight() -> dict[str, object]:
    required_env = ("MARKETHUB_DB_HOST", "MARKETHUB_DB_PORT", "MARKETHUB_DB_NAME", "MARKETHUB_DB_USER", "MARKETHUB_DB_PASSWORD")
    missing_env = [name for name in required_env if not os.environ.get(name)]
    if missing_env:
        raise RuntimeError(f"missing database environment: {missing_env}")
    with _connect() as connection:
        rows = connection.execute(
            "select name,to_regclass(name) is not null present from unnest(%s::text[]) name order by name",
            (["fact.stock_daily_1d", "fact.stock_bar_1m", "fact.stock_suspension_history", "ref.stock", "ref.trade_calendar"],),
        ).fetchall()
        extension = connection.execute("select extversion from pg_extension where extname='timescaledb'").fetchone()
    missing_tables = [str(row["name"]) for row in rows if not bool(row["present"])]
    if missing_tables or extension is None:
        raise RuntimeError(f"preflight failed: missing_tables={missing_tables}, timescaledb={extension}")
    return {
        "migration_id": MIGRATION_ID, "host": socket.gethostname(), "database_host": os.environ["MARKETHUB_DB_HOST"],
        "database_name": os.environ["MARKETHUB_DB_NAME"], "timescaledb": str(extension["extversion"]),
        "tables": [dict(row) for row in rows], "ready": True,
    }


def apply(start: date | None = None, end: date | None = None) -> dict[str, object]:
    result = {"migration_id": MIGRATION_ID, "preflight": preflight()}
    result["daily_coverage"] = build_current_stock_daily_coverage()
    # Historical daily gaps are recorded by the read model and exposed to
    # callers.  They do not prevent the migration from building the other
    # read models or from continuing development and backtests.  Endpoints
    # that require a complete window still inspect the recorded gaps and
    # return DATA_INCOMPLETE with the repair details.
    result["daily_coverage_incomplete"] = not bool(result["daily_coverage"].get("complete"))
    result["stock_1m_coverage"] = build_stock_1m_daily_coverage(start, end)
    if not result["stock_1m_coverage"]["complete"]:
        raise RuntimeError("stock 1m coverage is incomplete; repair the gaps before retrying this migration")
    result["verified"] = verify()
    return result


def _current_builds(connection: psycopg.Connection[Any]) -> tuple[dict[str, dict[str, Any]], int]:
    versions = connection.execute("select dataset_id,baseline_id,generation from audit.dataset_version_state").fetchall()
    current = {
        row["dataset_id"]: dataset_version_from_state(row["dataset_id"], row["baseline_id"], row["generation"])
        for row in versions
    }
    states = connection.execute(
        "select dataset_id,dataset_version,status,source_generation,coverage_ready,complete,row_count,checksum_sha256 from readmodel.dataset_build_state "
        "where dataset_id in ('stock_daily_1d','stock_bar_1m') and dataset_version=any(%s::text[])",
        (list(current.values()),),
    ).fetchall()
    latest = {row["dataset_id"]: dict(row) for row in states if current.get(row["dataset_id"]) == row["dataset_version"] and row["dataset_version"]}
    required = {"stock_daily_1d", "stock_bar_1m"}
    generations = {row["dataset_id"]: row["generation"] for row in versions}
    allowed = {
        "stock_daily_1d": {"coverage_pending", "ready", "parquet_pending", "online"},
        "stock_bar_1m": {"ready", "online"},
    }
    if set(latest) != required or not all(
        row["status"] in allowed[key] and row["source_generation"] == generations[key]
        and row["coverage_ready"] and row["row_count"] > 0
        and (key == "stock_daily_1d" or row["complete"])
        for key, row in latest.items()
    ):
        raise RuntimeError(f"readmodel state incomplete: {latest}")
    if len(versions) < 8:
        raise RuntimeError(f"dataset version registry incomplete: {len(versions)}")
    return latest, len(versions)


def verify() -> dict[str, object]:
    with _connect() as connection:
        connection.execute("set transaction isolation level repeatable read")
        latest, dataset_count = _current_builds(connection)
        minute = inspect_stock_1m_daily_coverage(connection)
        recorded = latest["stock_bar_1m"]
        if (not minute["complete"] or recorded["checksum_sha256"] != minute["checksum_sha256"]
                or recorded["row_count"] != minute["groups"]):
            raise RuntimeError(f"stock 1m coverage differs from the current build: {minute}")
        samples = connection.execute(
            "select coverage.market,coverage.code,coverage.trade_date,coverage.row_count,actual.actual_rows "
            "from (select market,code,trade_date,row_count from readmodel.stock_bar_1m_daily_coverage "
            "order by trade_date desc,code,market limit 20) coverage cross join lateral ("
            "select count(*)::int actual_rows from fact.stock_bar_1m bars where bars.market=coverage.market and bars.code=coverage.code "
            "and bars.bar_time>=coverage.trade_date::timestamp and bars.bar_time<coverage.trade_date::timestamp+interval '1 day') actual "
            "order by coverage.trade_date desc,coverage.code,coverage.market",
        ).fetchall()
    mismatches = [dict(row) for row in samples if int(row["row_count"]) != int(row["actual_rows"])]
    if mismatches:
        raise RuntimeError(f"stock 1m coverage mismatch: {mismatches}")
    # Verify the scanned versions still identify the current publications.
    with _connect() as connection:
        connection.execute("set transaction isolation level repeatable read")
        confirmed, _ = _current_builds(connection)
    if confirmed != latest:
        raise RuntimeError("readmodel state changed during verification")
    daily_complete = bool(latest["stock_daily_1d"]["complete"])
    return {
        "migration_id": MIGRATION_ID,
        "ready": daily_complete and bool(latest["stock_bar_1m"]["complete"]),
        "daily_coverage_complete": daily_complete,
        "states": latest,
        "dataset_count": dataset_count,
        "minute_samples": len(samples),
        "minute_mismatches": mismatches,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("preflight", "apply", "verify"))
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = preflight() if args.action == "preflight" else apply(args.start, args.end) if args.action == "apply" else verify()
    encoded = json.dumps(result, ensure_ascii=False, indent=2, default=str) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        temporary = args.output.with_suffix(args.output.suffix + ".tmp")
        temporary.write_text(encoded, encoding="utf-8")
        os.replace(temporary, args.output)
    print(encoded, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
