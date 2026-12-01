from __future__ import annotations

from datetime import date, timedelta
import hashlib
import json
import os
from typing import Any

import psycopg
from psycopg.rows import dict_row

from quotemux.common import EXPECTED_INTRADAY_BAR_TIMES
from services.dataset_versions import dataset_version_from_state


DATASET_ID = "stock_bar_1m"


def _connect() -> psycopg.Connection[Any]:
    return psycopg.connect(
        host=os.environ["MARKETHUB_DB_HOST"], port=int(os.environ["MARKETHUB_DB_PORT"]),
        dbname=os.environ["MARKETHUB_DB_NAME"], user=os.environ["MARKETHUB_DB_USER"],
        password=os.environ["MARKETHUB_DB_PASSWORD"], connect_timeout=10, row_factory=dict_row,
        application_name="markethub-stock-1m-coverage-readmodel",
    )


def _next_month(value: date) -> date:
    return date(value.year + (value.month == 12), 1 if value.month == 12 else value.month + 1, 1)


def _finalize(
    connection: psycopg.Connection[Any], start: date | None = None, end: date | None = None,
    *, expected_state: dict[str, Any] | None = None,
) -> dict[str, object]:
    state = connection.execute(
        "select baseline_id,generation from audit.dataset_version_state where dataset_id=%s", (DATASET_ID,),
    ).fetchone()
    if state is None:
        raise RuntimeError("stock_bar_1m dataset state unavailable")
    if expected_state is not None and state != expected_state:
        raise RuntimeError("stock_bar_1m generation changed during coverage rebuild")
    generation = int(state["generation"])
    dataset_version = dataset_version_from_state(DATASET_ID, str(state["baseline_id"]), generation)
    # Bind the bounds before scanning the hypertable so Timescale can plan
    # chunk access with concrete dates. Both queries use the same snapshot.
    totals = connection.execute(
        "select count(*)::bigint groups,coalesce(sum(row_count),0)::bigint rows,"
        "min(trade_date) first,max(trade_date) last,"
        "least(%s::date,min(trade_date),(select min(bar_time)::date from fact.stock_bar_1m)) validation_first,"
        "greatest(%s::date,max(trade_date),(select max(bar_time)::date from fact.stock_bar_1m),"
        "(select max(trade_date) from fact.stock_daily_1d)) validation_last "
        "from readmodel.stock_bar_1m_daily_coverage",
        (start, end),
    ).fetchone()
    summary = dict(totals or {})
    first, last = summary.pop("validation_first"), summary.pop("validation_last")
    grid = list(EXPECTED_INTRADAY_BAR_TIMES["1m"])
    validation = connection.execute(
        """
        with bounds as (
            select %s::date as first, %s::date as last
        ), open_dates as (
            select distinct calendar.trade_date from ref.trade_calendar calendar, bounds
            where calendar.is_open and calendar.trade_date between bounds.first and bounds.last
        ), expected as (
            select daily.market, daily.code, daily.trade_date
            from open_dates join fact.stock_daily_1d daily using (trade_date)
            where not daily.is_suspended and not exists (
                select 1 from fact.stock_suspension_history suspension
                where suspension.market=daily.market and suspension.code=daily.code
                  and suspension.status='suspended' and daily.volume=0 and daily.amount=0
                  and daily.trade_date between suspension.suspend_start_date and suspension.suspend_end_date
            )
        ), actual as (
            select market, code, bar_time::date as trade_date, count(*) as total,
                   min(bar_time) as first_bar, max(bar_time) as last_bar,
                   count(*) filter (where bar_time::time in (select unnest(%s::time[]))
                       and open is not null and high is not null and low is not null
                       and close is not null and volume is not null and amount is not null) as valid
            from fact.stock_bar_1m
            where bar_time >= %s::date and bar_time < %s::date + 1
            group by market, code, bar_time::date
        )
        select (select count(*) from expected) as eligible,
               (select count(*) from open_dates d where not exists (
                   select 1 from fact.stock_daily_1d daily where daily.trade_date=d.trade_date
               )) as missing_daily_dates,
               (select count(distinct daily.trade_date) from fact.stock_daily_1d daily, bounds
                where daily.trade_date between bounds.first and bounds.last and not exists (
                    select 1 from open_dates d where d.trade_date=daily.trade_date
                )) as missing_calendar_dates,
               (select count(*) from expected e full join actual a using (market,code,trade_date)
                full join readmodel.stock_bar_1m_daily_coverage c using (market,code,trade_date)
                where e.code is null or a.valid is distinct from %s::bigint
                   or a.total is distinct from a.valid or c.row_count is distinct from a.valid
                   or c.first_bar_time is distinct from a.first_bar or c.last_bar_time is distinct from a.last_bar) as gaps
        """,
        (first, last, grid, first, last, len(grid)),
    ).fetchone()
    assert validation is not None
    complete = bool(validation["eligible"]) and not (
        validation["missing_daily_dates"] or validation["missing_calendar_dates"] or validation["gaps"]
    )
    status = "ready" if complete else "coverage_pending"
    error = "" if complete else f"minute coverage incomplete: {dict(validation)}"
    digest = hashlib.sha256(json.dumps(summary, sort_keys=True, default=str).encode()).hexdigest()
    connection.execute(
        "insert into readmodel.dataset_build_state(dataset_id,dataset_version,status,source_generation,coverage_ready,complete,row_count,checksum_sha256,built_at_utc,error_message,updated_at_utc) "
        "values(%s,%s,%s,%s,%s,%s,%s,%s,clock_timestamp(),%s,clock_timestamp()) on conflict(dataset_id,dataset_version) do update set "
        "status=excluded.status,source_generation=excluded.source_generation,coverage_ready=excluded.coverage_ready,complete=excluded.complete,row_count=excluded.row_count,"
        "checksum_sha256=excluded.checksum_sha256,built_at_utc=excluded.built_at_utc,error_message=excluded.error_message,updated_at_utc=clock_timestamp()",
        (DATASET_ID, dataset_version, status, generation, complete, complete, int(summary["groups"]), digest, error),
    )
    return {
        "dataset_id": DATASET_ID,
        "dataset_version": dataset_version,
        "generation": generation,
        "groups": int(summary.get("groups", 0)),
        "rows": int(summary.get("rows", 0)),
        "first": str(summary.get("first") or ""),
        "last": str(summary.get("last") or ""),
        "checksum_sha256": digest,
        "complete": complete,
        "validation": dict(validation),
    }


def finalize_stock_1m_daily_coverage_state() -> dict[str, object]:
    """Validate minute facts and record readiness against the same database snapshot."""
    with _connect() as connection:
        connection.execute("set transaction isolation level repeatable read")
        return _finalize(connection)


def build_stock_1m_daily_coverage(start: date | None = None, end: date | None = None) -> dict[str, object]:
    with _connect() as connection:
        connection.execute("set transaction isolation level repeatable read")
        state = connection.execute(
            "select baseline_id,generation from audit.dataset_version_state where dataset_id=%s", (DATASET_ID,),
        ).fetchone()
        if state is None:
            raise RuntimeError("stock_bar_1m dataset state unavailable")
        bounds = connection.execute(
            "select min(bar_time)::date first,max(bar_time)::date last from fact.stock_bar_1m"
        ).fetchone()
    first = start or bounds["first"]
    last = end or bounds["last"]
    if first is None or last is None or first > last:
        raise ValueError("empty stock 1m coverage range")
    current = first.replace(day=1)
    month_results: list[dict[str, object]] = []
    while current <= last:
        next_month = _next_month(current)
        chunk_start = max(first, current)
        chunk_end = min(last + timedelta(days=1), next_month)
        with _connect() as connection:
            connection.execute("set transaction isolation level repeatable read")
            chunk_state = connection.execute(
                "select baseline_id,generation from audit.dataset_version_state where dataset_id=%s", (DATASET_ID,),
            ).fetchone()
            if chunk_state != state:
                raise RuntimeError("stock_bar_1m generation changed during coverage rebuild")
            connection.execute(
                "delete from readmodel.stock_bar_1m_daily_coverage where trade_date >= %s and trade_date < %s",
                (chunk_start, chunk_end),
            )
            inserted = connection.execute(
                "insert into readmodel.stock_bar_1m_daily_coverage(market,code,trade_date,row_count,first_bar_time,last_bar_time,updated_at) "
                "select market,btrim(code),bar_time::date,count(*)::int,min(bar_time),max(bar_time),clock_timestamp() from fact.stock_bar_1m "
                "where bar_time >= %s::date and bar_time < %s::date group by market,btrim(code),bar_time::date",
                (chunk_start, chunk_end),
            ).rowcount
        month_results.append({"start": chunk_start.isoformat(), "end_exclusive": chunk_end.isoformat(), "groups": inserted})
        current = next_month
    with _connect() as connection:
        connection.execute("set transaction isolation level repeatable read")
        finalized = _finalize(connection, first, last, expected_state=state)
    return {**finalized, "start": first.isoformat(), "end": last.isoformat(), "months": month_results}
