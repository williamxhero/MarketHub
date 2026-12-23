from __future__ import annotations

from datetime import date, timedelta
import hashlib
import json
import os
from typing import Any

import psycopg
from psycopg.rows import dict_row

from quotemux.common import EXPECTED_INTRADAY_BAR_TIMES
from quotemux.stock_scope import stock_market_condition, valid_stock_minute
from services.dataset_versions import STOCK_1M_DATASET_ID, dataset_version_from_state


DATASET_ID = STOCK_1M_DATASET_ID
STOCK_DAILY_ZERO_EPSILON = 1e-12
CONFIRMED_STOCK_1M_SUSPENSION = """
    daily.is_suspended is true
    and abs(coalesce(daily.volume, 0)) < {STOCK_DAILY_ZERO_EPSILON}
    and abs(coalesce(daily.amount, 0)) < {STOCK_DAILY_ZERO_EPSILON}
    and exists (
        select 1 from fact.stock_suspension_history suspension
        where suspension.market=daily.market and suspension.code=daily.code
          and suspension.status='suspended'
          and daily.trade_date between suspension.suspend_start_date and suspension.suspend_end_date
    )
""".format(STOCK_DAILY_ZERO_EPSILON=STOCK_DAILY_ZERO_EPSILON)


def _connect() -> psycopg.Connection[Any]:
    return psycopg.connect(
        host=os.environ["MARKETHUB_DB_HOST"], port=int(os.environ["MARKETHUB_DB_PORT"]),
        dbname=os.environ["MARKETHUB_DB_NAME"], user=os.environ["MARKETHUB_DB_USER"],
        password=os.environ["MARKETHUB_DB_PASSWORD"], connect_timeout=10, row_factory=dict_row,
        application_name="markethub-stock-1m-coverage-readmodel",
    )


def _next_month(value: date) -> date:
    return date(value.year + (value.month == 12), 1 if value.month == 12 else value.month + 1, 1)


def _dataset_state(connection: psycopg.Connection[Any]) -> dict[str, Any]:
    state = connection.execute(
        "select baseline_id,generation from audit.dataset_version_state where dataset_id=%s", (DATASET_ID,),
    ).fetchone()
    if state is None or not state["baseline_id"].strip() or state["generation"] < 1:
        raise RuntimeError("stock_bar_1m dataset state unavailable")
    return state


def _require_generation(connection: psycopg.Connection[Any], expected: dict[str, Any]) -> None:
    if _dataset_state(connection) != expected:
        raise RuntimeError("stock_bar_1m generation changed during coverage rebuild")


def inspect_stock_1m_daily_coverage(
    connection: psycopg.Connection[Any], start: date | None = None, end: date | None = None,
) -> dict[str, Any]:
    """Check the retained SH/SZ minute horizon in the caller's repeatable-read snapshot."""
    # Bind the bounds before scanning the hypertable so Timescale can plan
    # chunk access with concrete dates. Both queries use the same snapshot.
    totals = connection.execute(
        "select count(*)::bigint groups,coalesce(sum(row_count),0)::bigint rows,"
        "min(trade_date) first,max(trade_date) last,"
        f"least(%s::date,min(trade_date),(select min(bar_time)::date from fact.stock_bar_1m bars "
        f"where {stock_market_condition('bars')})) validation_first,"
        f"greatest(%s::date,max(trade_date),(select max(bar_time)::date from fact.stock_bar_1m bars "
        f"where {stock_market_condition('bars')}),"
        f"(select max(trade_date) from fact.stock_daily_1d daily where {stock_market_condition('daily')})) validation_last "
        f"from readmodel.stock_bar_1m_daily_coverage coverage where {stock_market_condition('coverage')}",
        (start, end),
    ).fetchone()
    summary = dict(totals or {})
    first, last = summary.pop("validation_first"), summary.pop("validation_last")
    grid = list(EXPECTED_INTRADAY_BAR_TIMES["1m"])
    validation = connection.execute(
        f"""
        with bounds as (
            select %s::date as first, %s::date as last
        ), open_dates as (
            select distinct calendar.trade_date from ref.trade_calendar calendar, bounds
            where calendar.exchange='SHSE' and calendar.is_open
              and calendar.trade_date between bounds.first and bounds.last
        ), expected as (
            select daily.market, daily.code, daily.trade_date
            from open_dates join fact.stock_daily_1d daily using (trade_date)
            where {stock_market_condition("daily")} and not ({CONFIRMED_STOCK_1M_SUSPENSION})
        ), actual as (
            select market, code, bar_time::date as trade_date, count(*) as total,
                   min(bar_time) as first_bar, max(bar_time) as last_bar,
                   -- The fact primary key makes each time unique per security.
                   -- Upper bounds also reject NaN (larger than Infinity in PostgreSQL).
                   count(*) filter (where bar_time::time in (select unnest(%s::time[]))
                       and low > 0 and high < 'Infinity'::float8
                       and open between low and high and close between low and high
                       and volume >= 0 and amount >= 0 and amount < 'Infinity'::float8) as valid
            from fact.stock_bar_1m bars
            where {stock_market_condition("bars")} and bar_time >= %s::date and bar_time < %s::date + 1
            group by market, code, bar_time::date
        ), scoped_coverage as (
            select market, code, trade_date, row_count, first_bar_time, last_bar_time
            from readmodel.stock_bar_1m_daily_coverage coverage
            where {stock_market_condition("coverage")}
        )
        select counts.eligible,
               (select count(*) from open_dates d where not exists (
                   select 1 from expected e where e.trade_date=d.trade_date
               )) as missing_daily_dates,
               (select count(distinct daily.trade_date) from fact.stock_daily_1d daily, bounds
                where {stock_market_condition("daily")}
                  and daily.trade_date between bounds.first and bounds.last and not exists (
                    select 1 from open_dates d where d.trade_date=daily.trade_date
                )) as missing_calendar_dates,
               (select count(*) from fact.stock_daily_1d daily, bounds
                where {stock_market_condition("daily")}
                  and daily.trade_date between bounds.first and bounds.last and daily.is_suspended
                  and (abs(coalesce(daily.volume, 0)) >= %s
                       or abs(coalesce(daily.amount, 0)) >= %s)) as conflicting_suspensions,
               -- A group-count mismatch proves incompleteness without scanning
               -- all bars. Equal counts still require the exact key comparison.
               case when counts.eligible <> %s::bigint then null::bigint else (
                   select count(*) from expected e full join actual a using (market,code,trade_date)
                   full join scoped_coverage c using (market,code,trade_date)
                   where e.code is null or a.valid is distinct from %s::bigint
                      or a.total is distinct from a.valid or c.row_count is distinct from a.valid
                      or c.first_bar_time is distinct from a.first_bar or c.last_bar_time is distinct from a.last_bar
               ) end as gaps
        from (select count(*) as eligible from expected) counts
        """,
        (first, last, grid, first, last, STOCK_DAILY_ZERO_EPSILON, STOCK_DAILY_ZERO_EPSILON,
         summary["groups"], len(grid)),
    ).fetchone()
    if validation is None:
        raise RuntimeError("stock_bar_1m coverage validation unavailable")
    validation["summary_groups"] = summary["groups"]
    validation["fact_scan"] = validation["gaps"] is not None
    complete = bool(validation["eligible"]) and validation["gaps"] == 0 and not (
        validation["missing_daily_dates"] or validation["missing_calendar_dates"] or validation["conflicting_suspensions"]
    )
    digest = hashlib.sha256(json.dumps(summary, sort_keys=True, default=str).encode()).hexdigest()
    return {
        "groups": int(summary["groups"]),
        "rows": int(summary["rows"]),
        "first": str(summary["first"] or ""),
        "last": str(summary["last"] or ""),
        "checksum_sha256": digest,
        "complete": complete,
        "validation": dict(validation),
    }


def _finalize(
    connection: psycopg.Connection[Any], start: date | None = None, end: date | None = None,
    *, expected_state: dict[str, Any] | None = None,
) -> dict[str, object]:
    state = _dataset_state(connection)
    if expected_state is not None and state != expected_state:
        raise RuntimeError("stock_bar_1m generation changed during coverage rebuild")
    generation = int(state["generation"])
    dataset_version = dataset_version_from_state(DATASET_ID, str(state["baseline_id"]), generation)
    snapshot = inspect_stock_1m_daily_coverage(connection, start, end)
    complete = snapshot["complete"]
    status = "ready" if complete else "coverage_pending"
    error = "" if complete else f"minute coverage incomplete: {snapshot['validation']}"
    # A repeatable-read snapshot cannot observe a generation change during the
    # full scan. Check independently before publication. The version key always
    # names the scanned snapshot, never a newer concurrent writer's generation.
    with _connect() as probe:
        _require_generation(probe, state)
    connection.execute(
        "insert into readmodel.dataset_build_state(dataset_id,dataset_version,status,source_generation,coverage_ready,complete,row_count,checksum_sha256,built_at_utc,error_message,updated_at_utc) "
        "values(%s,%s,%s,%s,%s,%s,%s,%s,clock_timestamp(),%s,clock_timestamp()) on conflict(dataset_id,dataset_version) do update set "
        "status=excluded.status,source_generation=excluded.source_generation,coverage_ready=excluded.coverage_ready,complete=excluded.complete,row_count=excluded.row_count,"
        "checksum_sha256=excluded.checksum_sha256,built_at_utc=excluded.built_at_utc,error_message=excluded.error_message,updated_at_utc=clock_timestamp()",
        (DATASET_ID, dataset_version, status, generation, complete, complete, snapshot["groups"], snapshot["checksum_sha256"], error),
    )
    return {"dataset_id": DATASET_ID, "dataset_version": dataset_version, "generation": generation, **snapshot}


def finalize_stock_1m_daily_coverage_state() -> dict[str, object]:
    """Validate minute facts and record readiness against the same database snapshot."""
    with _connect() as connection:
        connection.execute("set transaction isolation level repeatable read")
        result = _finalize(connection)
    return result


def build_stock_1m_daily_coverage(start: date | None = None, end: date | None = None) -> dict[str, object]:
    with _connect() as connection:
        connection.execute("set transaction isolation level repeatable read")
        state = _dataset_state(connection)
        bounds = connection.execute(
            "select min(bar_time)::date first,max(bar_time)::date last from fact.stock_bar_1m bars "
            f"where {stock_market_condition('bars')}"
        ).fetchone()
    first = start or bounds["first"]
    last = end or bounds["last"]
    if first is None or last is None or first > last:
        raise ValueError("empty stock 1m coverage range")
    dataset_version = dataset_version_from_state(DATASET_ID, str(state["baseline_id"]), int(state["generation"]))
    with _connect() as connection:
        _require_generation(connection, state)
        if (start is not None or end is not None) and connection.execute(
            "select 1 from ref.trade_calendar where exchange='SHSE' and is_open "
            "and trade_date between %s and %s limit 1", (first, last),
        ).fetchone() is None:
            raise ValueError("no open dates in stock 1m coverage range")
        connection.execute(
            "insert into readmodel.dataset_build_state(dataset_id,dataset_version,status,source_generation,coverage_ready,complete,row_count,updated_at_utc) "
            "values(%s,%s,'building',%s,false,false,0,clock_timestamp()) on conflict(dataset_id,dataset_version) do update set "
            "status='building',coverage_ready=false,complete=false,error_message='',updated_at_utc=clock_timestamp()",
            (DATASET_ID, dataset_version, state["generation"]),
        )
    try:
        return _rebuild_months(first, last, state)
    except BaseException as exc:
        with _connect() as connection:
            connection.execute(
                "update readmodel.dataset_build_state set status='failed',coverage_ready=false,complete=false,"
                "error_message=%s,updated_at_utc=clock_timestamp() "
                "where dataset_id=%s and dataset_version=%s and status='building'",
                (str(exc)[:4000], DATASET_ID, dataset_version),
            )
        raise


def _rebuild_months(first: date, last: date, state: dict[str, Any]) -> dict[str, object]:
    current = first.replace(day=1)
    month_results: list[dict[str, object]] = []
    while current <= last:
        next_month = _next_month(current)
        chunk_start = max(first, current)
        chunk_end = min(last + timedelta(days=1), next_month)
        with _connect() as connection:
            connection.execute("set transaction isolation level repeatable read")
            connection.execute("set local statement_timeout='0'")
            _require_generation(connection, state)
            connection.execute(
                "delete from readmodel.stock_bar_1m_daily_coverage coverage "
                f"where {stock_market_condition('coverage')} and trade_date >= %s and trade_date < %s",
                (chunk_start, chunk_end),
            )
            inserted = connection.execute(
                "insert into readmodel.stock_bar_1m_daily_coverage(market,code,trade_date,row_count,first_bar_time,last_bar_time,updated_at) "
                "select market,btrim(code),bar_time::date,count(*)::int,min(bar_time),max(bar_time),clock_timestamp() "
                "from fact.stock_bar_1m bars "
                f"where {stock_market_condition('bars')} and {valid_stock_minute('bars')} "
                "and bar_time >= %s::date and bar_time < %s::date "
                "group by market,btrim(code),bar_time::date "
                "having count(distinct bars.bar_time) = %s",
                (chunk_start, chunk_end, len(EXPECTED_INTRADAY_BAR_TIMES["1m"])),
            ).rowcount
        month_results.append({"start": chunk_start.isoformat(), "end_exclusive": chunk_end.isoformat(), "groups": inserted})
        current = next_month
    with _connect() as connection:
        connection.execute("set transaction isolation level repeatable read")
        finalized = _finalize(connection, first, last, expected_state=state)
    return {**finalized, "start": first.isoformat(), "end": last.isoformat(), "months": month_results}
